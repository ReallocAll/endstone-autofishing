from __future__ import annotations

from dataclasses import dataclass
from types import ModuleType

import bedrock_protocol as bp


class ProtocolError(ValueError):
    pass


@dataclass(slots=True, frozen=True)
class UseTemplate:
    transaction: object


def select_codec(protocol: int) -> ModuleType:
    revisions = {
        int(name[1:]): codec
        for name, codec in vars(bp).items()
        if name.startswith("v") and name[1:].isdigit() and isinstance(codec, ModuleType)
    }
    selected = max((number for number in revisions if number <= protocol), default=None)
    if selected is None:
        raise ProtocolError("No Bedrock packet codec at or below the server protocol")
    return revisions[selected]


class FishingWire:
    """Versioned packet codec for the server's fishing interactions."""

    def __init__(self, protocol: int) -> None:
        self.codec = select_codec(protocol)
        packets = {packet.__name__: packet for packet in self.codec.packets.values()}
        self.auth_type = packets["PlayerAuthInputPacket"]
        self.inventory_type = packets["InventoryTransactionPacket"]
        self.inventory_content_type = packets["InventoryContentPacket"]
        self.inventory_slot_type = packets["InventorySlotPacket"]
        self.player_inventory_id = self.inventory_content_type().inventory_id
        self.actor_event_type = packets["ActorEventPacket"]
        flags = self.auth_type.InputData
        self.interaction = flags.PERFORM_ITEM_INTERACTION
        self.blocked_flags = frozenset((
            flags.PERFORM_BLOCK_ACTIONS,
            flags.PERFORM_ITEM_STACK_REQUEST,
            flags.IS_IN_CLIENT_PREDICTED_VEHICLE,
        ))
        self.hooktime = type(self.actor_event_type().event_id).FISHHOOK_HOOKTIME

    def _decode(self, packet_type: type, payload: bytes):
        try:
            return self.codec.decode(packet_type, payload)
        except bp.DecodeError as exc:
            raise ProtocolError(str(exc)) from exc

    def learn(self, payload: bytes) -> UseTemplate:
        packet = self._decode(self.inventory_type, payload)
        request = packet.legacy_request_id
        if getattr(request, "raw_id", request) != 0 or packet.legacy_set_item_slots:
            raise ProtocolError("Legacy request slots are not supported for fishing")
        transaction = getattr(packet, "variant_transaction", getattr(packet, "transaction", None))
        if type(transaction).__name__ not in ("ItemUseInventoryTransaction", "CerealizedItemUseInventoryTransaction"):
            raise ProtocolError("Not an item-use inventory transaction")
        packed = self.auth_type().item_use_transaction
        if packed is None:
            packed = getattr(
                self.codec, "PackedItemUseLegacyInventoryTransaction", bp.PackedItemUseLegacyInventoryTransaction
            )()
        if type(packed.transaction) is type(transaction):
            packed.transaction = transaction
        else:
            # Older flag-gated input packets represent the same item-use action
            # with an action list rather than a nested InventoryTransaction.
            target = packed.transaction
            if not hasattr(target, "actions") or not hasattr(transaction, "transaction"):
                raise ProtocolError("Item-use transaction layout is incompatible")
            try:
                target.actions = transaction.transaction.actions
                for field in (
                    "action_type", "trigger_type", "pos", "face", "slot", "item",
                    "from_pos", "click_pos", "target_block_id", "client_predicted_result",
                    "client_cooldown_state",
                ):
                    if hasattr(target, field):
                        value = getattr(transaction, field)
                        current = getattr(target, field)
                        if hasattr(current, "value"):
                            value = type(current)(int(value))
                        setattr(target, field, value)
                packed.transaction = target
            except (TypeError, ValueError, AttributeError) as exc:
                raise ProtocolError("Item-use transaction cannot be represented by this codec") from exc
        return UseTemplate(packed)

    def inject(self, payload: bytes, template: UseTemplate) -> bytes:
        packet = self._decode(self.auth_type, payload)
        flags = packet.input_data
        blocked = self.blocked_flags | {self.interaction}
        if isinstance(flags, int):
            if any(flags & (1 << int(flag)) for flag in blocked):
                raise ProtocolError("Current tick already carries an incompatible input action")
            packet.input_data = flags | (1 << int(self.interaction))
        else:
            if blocked.intersection(flags) or any(
                getattr(packet, name, None) is not None
                for name in (
                    "item_use_transaction", "item_stack_request", "player_block_actions",
                    "vehicle_rot", "client_predicted_vehicle",
                )
            ):
                raise ProtocolError("Current tick already carries an incompatible input action")
            packet.input_data = sorted(set(flags) | {self.interaction}, key=int)
        try:
            packet.item_use_transaction = template.transaction
            return self.codec.encode(packet)
        except (bp.EncodeError, TypeError, ValueError) as exc:
            raise ProtocolError(str(exc)) from exc

    def refresh_item(self, packet_id: int, payload: bytes, template: UseTemplate) -> bool | None:
        """Use the server's current inventory descriptor for the learned item-use action.

        Return None for unrelated inventory updates, False if the held item
        changed, and True after replacing the descriptor.
        """
        transaction = template.transaction.transaction
        slot = int(transaction.slot)
        if packet_id == self.inventory_content_type.ID:
            packet = self._decode(self.inventory_content_type, payload)
            if packet.inventory_id != self.player_inventory_id or not 0 <= slot < len(packet.slots):
                return None
            item = packet.slots[slot]
        elif packet_id == self.inventory_slot_type.ID:
            packet = self._decode(self.inventory_slot_type, payload)
            if packet.inventory_id != self.player_inventory_id or int(packet.slot) != slot:
                return None
            item = packet.item
        else:
            return None

        if int(item.id) != int(transaction.item.id) or int(item.stack_size) != int(transaction.item.stack_size):
            return False
        transaction.item = item
        return True

    def actor_event(self, payload: bytes) -> tuple[int, int]:
        packet = self._decode(self.actor_event_type, payload)
        return packet.runtime_id, int(packet.event_id)
