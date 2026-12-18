import importlib.util
import sys
from pathlib import Path

import bedrock_protocol as bp

path = Path(__file__).resolve().parents[2] / "src/endstone_autofishing/protocol.py"
spec = importlib.util.spec_from_file_location("af_protocol", path)
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)


def expect_error(fn):
    try:
        fn()
    except mod.ProtocolError:
        return
    raise AssertionError("expected ProtocolError")


for version in (2168, 2193, 2225, 2259):
    if not hasattr(bp, f"v{version}"):
        continue
    wire = mod.FishingWire(version)
    codec = wire.codec
    inv = wire.inventory_type()
    tx_type = getattr(codec, "ItemUseInventoryTransaction", bp.ItemUseInventoryTransaction)
    inv.variant_transaction = tx_type()
    template = wire.learn(codec.encode(inv))
    auth = wire.auth_type(client_tick=101)
    auth.input_data = [wire.auth_type.InputData.JUMPING, wire.auth_type.InputData.SPRINTING]
    original = codec.encode(auth)
    modified = codec.decode(wire.auth_type, wire.inject(original, template))
    assert modified.client_tick == auth.client_tick
    assert modified.rot == auth.rot and modified.pos == auth.pos
    assert wire.interaction in modified.input_data
    assert modified.item_use_transaction == template.transaction
    for flag in wire.blocked_flags | {wire.interaction}:
        auth.input_data = [flag]
        expect_error(lambda: wire.inject(codec.encode(auth), template))
    expect_error(lambda: wire.learn(codec.encode(wire.inventory_type())))
    expect_error(lambda: wire.inject(b"", template))
    # Server inventory events are authoritative for the complete rod descriptor,
    # including its hook NBT and network stack ID. Ignore unrelated slots.
    base_item = bp.SerializedNetworkItemStackDescriptor(id=395, stack_size=1, net_id_variant=1)
    tx = tx_type(slot=2, item=base_item)
    rod_template = wire.learn(codec.encode(wire.inventory_type(variant_transaction=tx)))
    updated = bp.SerializedNetworkItemStackDescriptor(
        id=395, stack_size=1, net_id_variant=2, user_data_buffer=b"FishingHookId"
    )
    ordinary = bp.SerializedNetworkItemStackDescriptor()
    content = wire.inventory_content_type(slots=[ordinary, ordinary, updated])
    assert wire.refresh_item(wire.inventory_content_type.ID, codec.encode(content), rod_template) is True
    assert rod_template.transaction.transaction.item == updated
    before = rod_template.transaction.transaction.item
    unrelated = wire.inventory_slot_type(slot=1, item=base_item)
    assert wire.refresh_item(wire.inventory_slot_type.ID, codec.encode(unrelated), rod_template) is None
    assert rod_template.transaction.transaction.item == before
    newer = bp.SerializedNetworkItemStackDescriptor(
        id=395, stack_size=1, net_id_variant=3, user_data_buffer=b""
    )
    change = wire.inventory_slot_type(slot=2, item=newer)
    assert wire.refresh_item(wire.inventory_slot_type.ID, codec.encode(change), rod_template) is True
    assert rod_template.transaction.transaction.item == newer
    changed_rod = bp.SerializedNetworkItemStackDescriptor(id=0, stack_size=0)
    change = wire.inventory_slot_type(slot=2, item=changed_rod)
    assert wire.refresh_item(wire.inventory_slot_type.ID, codec.encode(change), rod_template) is False
    assert rod_template.transaction.transaction.item == newer

    actor = wire.actor_event_type(runtime_id=0x123456789, event_id=wire.hooktime)
    assert wire.actor_event(codec.encode(actor)) == (actor.runtime_id, int(wire.hooktime))

versions = sorted(int(name[1:]) for name in vars(bp) if name.startswith("v") and name[1:].isdigit())
assert mod.FishingWire(versions[-1] + 1).codec is getattr(bp, f"v{versions[-1]}")
print("protocol tests: OK")
