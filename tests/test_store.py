from __future__ import annotations

import json
import time

import pytest

from fluorite.config import Config
from fluorite.store import (
    FlagError,
    FlagStore,
    flag_type,
    format_layer_text,
    inspect_import_text,
    normalize_name,
    normalize_value,
    parse_flag_text,
    parse_import_text,
    parse_layer_text,
)


def test_flag_typing_and_normalization():
    assert flag_type("FFlagX") == "bool"
    assert flag_type("DFFlagX") == "bool"
    assert flag_type("FIntX") == "int"
    assert flag_type("DFIntX") == "int"
    assert flag_type("FStringX") == "string"
    assert flag_type("Other") == "raw"
    assert normalize_name("  FFlagX ") == "FFlagX"
    with pytest.raises(FlagError):
        normalize_name("1bad")
    with pytest.raises(FlagError):
        normalize_name("bad-name")
    assert normalize_value("FFlagX", True) == "True"
    assert normalize_value("FFlagX", "false") == "False"
    assert normalize_value("FFlagX", "maybe") == "maybe"
    assert normalize_value("FIntX", " 12 ") == "12"
    with pytest.raises(FlagError):
        normalize_value("FIntX", "1.5")
    assert normalize_value("FStringX", 123) == "123"
    with pytest.raises(FlagError):
        normalize_value("FStringX", "a\x00b")
    with pytest.raises(FlagError):
        normalize_value("FStringX", "x" * 5000)


def test_effective_merge_order_and_dynamic_reload(store):
    eff = store.effective()
    assert eff["FFlagExample"] == "True"
    assert eff["FIntExample"] == "42"
    # Dynamic reload flag is forced while auto_dynamic_reload is on.
    assert eff["DFIntSecondsBetweenDynamicVariableReloading"] == "1"

    # Layers apply in order: later layers win.
    store.create_layer("base", {"FFlagExample": "False", "FIntExample": "7"})
    store.create_layer("top", {"FIntExample": "9", "FFlagExtra": "True"})
    eff = store.effective()
    assert eff["FFlagExample"] == "False"
    assert eff["FIntExample"] == "9"
    assert eff["FFlagExtra"] == "True"

    # Pins beat layers.
    store.set_pin("FIntExample", 100)
    assert store.effective()["FIntExample"] == "100"

    # A disabled pin falls back to the layer value.
    store.set_pin_enabled("FIntExample", False)
    assert store.effective()["FIntExample"] == "9"
    detail = store.flag_detail("FIntExample")
    assert detail["pin"] is True and detail["pin_enabled"] is False
    assert detail["source"] == "layer"

    # Moving a layer changes which one wins.
    layers = store.layers_list()
    second = [l for l in layers if l["name"] == "top"][0]
    store.move_layer(second["id"], "bottom")
    assert store.effective()["FIntExample"] == "7"


def test_removing_flags_and_restoring(store):
    store.set_pin("FFlagExample", "False")
    store.set_pin("FFlagCustom", "True")
    store.delete_flag("FFlagExample")
    eff = store.effective()
    assert "FFlagExample" not in eff
    assert eff["FFlagCustom"] == "True"
    detail = store.flag_detail("FFlagExample")
    assert detail["deleted"] and detail["source"] == "removed"
    assert detail["pin"] is False
    store.restore_flag("FFlagExample")
    eff = store.effective()
    assert eff["FFlagExample"] == "True"  # pin was dropped by delete
    # Restoring a flag that is not deleted is harmless.
    store.restore_flag("FFlagExample")


def test_toggle_flag_cycles_pins_and_removals(store):
    # Unpinned baseline flag: first toggle removes it, second restores it.
    assert store.toggle_flag("FFlagExample") == "removed"
    assert store.flag_detail("FFlagExample")["deleted"] is True
    assert "FFlagExample" not in store.effective()
    assert store.toggle_flag("FFlagExample") == "restored"
    assert store.flag_detail("FFlagExample")["value"] == "True"
    assert store.effective()["FFlagExample"] == "True"

    # Pinned flag: toggles the enabled state without losing the value.
    store.set_pin("FIntExample", 120)
    assert store.toggle_flag("FIntExample") == "pin_disabled"
    assert store.flag_detail("FIntExample")["pin_enabled"] is False
    assert store.effective()["FIntExample"] == "42"
    assert store.toggle_flag("FIntExample") == "pin_enabled"
    assert store.flag_detail("FIntExample")["pin_enabled"] is True
    assert store.effective()["FIntExample"] == "120"
    with pytest.raises(FlagError):
        store.toggle_flag("bad-name")


def test_reset_clears_pin_and_deletion_but_keeps_layers(store):
    store.create_layer("l1", {"FFlagExample": "False"})
    store.set_pin("FIntExample", "1")
    store.delete_flag("FStringExample")
    store.reset_flag("FIntExample")
    store.reset_flag("FStringExample")
    eff = store.effective()
    assert eff["FIntExample"] == "42"
    assert eff["FStringExample"] == "hello"
    assert eff["FFlagExample"] == "False"
    store.clear_pins()
    assert store.pins == {} and not store.deleted
    assert store.effective()["FFlagExample"] == "False"


def test_dynamic_reload_flag_is_protected(store):
    with pytest.raises(FlagError):
        store.set_pin("DFIntSecondsBetweenDynamicVariableReloading", "5")
    # When the user turns auto reload off, the flag is ordinary.
    store.config.auto_dynamic_reload = False
    store._bump()
    store.set_pin("DFIntSecondsBetweenDynamicVariableReloading", "5")
    assert store.effective()["DFIntSecondsBetweenDynamicVariableReloading"] == "5"
    # Removing it should not be undone by auto reload when off.
    store.delete_flag("DFIntSecondsBetweenDynamicVariableReloading")
    assert "DFIntSecondsBetweenDynamicVariableReloading" not in store.effective()
    store.restore_flag("DFIntSecondsBetweenDynamicVariableReloading")
    store.config.auto_dynamic_reload = True
    store.reset_flag("DFIntSecondsBetweenDynamicVariableReloading")
    assert store.effective()["DFIntSecondsBetweenDynamicVariableReloading"] == "1"


def test_persistence_roundtrip(tmp_path, config, log, store):
    store.set_pin("FFlagExample", "False", enabled=False)
    store.set_pin("FFlagAdded", "True")
    store.delete_flag("FStringExample")
    layer = store.create_layer("fps", {"FIntExample": "240"}, description="unlock")
    store.move_layer(layer.id, "top")
    store.toggle_layer(layer.id, False)
    rev = store.revision

    reloaded = FlagStore(tmp_path / "store", config, log)
    assert reloaded.revision == 0
    detail = reloaded.flag_detail("FFlagExample")
    assert detail["pin"] is True and detail["pin_enabled"] is False
    assert reloaded.flag_detail("FFlagAdded")["value"] == "True"
    assert reloaded.flag_detail("FStringExample")["deleted"] is True
    layers = reloaded.layers_list()
    assert len(layers) == 1
    assert layers[0]["name"] == "fps"
    assert layers[0]["enabled"] is False
    assert layers[0]["flags"] == {"FIntExample": "240"}
    assert layers[0]["description"] == "unlock"
    # Baseline came from the on-disk cache.
    assert reloaded.baseline()["FFlagExample"] == "True"
    assert store.revision >= rev


def test_layer_text_parsing_and_formatting():
    flags = parse_layer_text(
        "# comment\nFFlagA = True\n\n FIntB=12 \nFStringC = a = b\n"
    )
    assert flags == {"FFlagA": "True", "FIntB": "12", "FStringC": "a = b"}
    text = format_layer_text(flags)
    assert parse_layer_text(text) == flags
    with pytest.raises(FlagError):
        parse_layer_text("not a pair")
    with pytest.raises(FlagError):
        parse_layer_text("FIntA = nope")


def test_layer_management_and_validation(store):
    with pytest.raises(FlagError):
        store.create_layer("")
    with pytest.raises(FlagError):
        store.create_layer("x" * 81)
    a = store.create_layer("Alpha", {"FFlagA": "True"})
    with pytest.raises(FlagError):
        store.create_layer("alpha")
    b = store.create_layer("Beta", {"FFlagB": "True"})
    c = store.create_layer("Gamma", {"FFlagC": "True"})
    ids = [l["id"] for l in store.layers_list()]
    assert ids == [a.id, b.id, c.id]

    store.move_layer(c.id, "top")
    assert [l["id"] for l in store.layers_list()] == [a.id, b.id, c.id]
    # "top" inserts at the end of the list (highest priority), so c stays last.
    store.move_layer(c.id, "up")
    assert [l["id"] for l in store.layers_list()] == [a.id, c.id, b.id]
    store.move_layer(c.id, "down")
    assert [l["id"] for l in store.layers_list()] == [a.id, b.id, c.id]
    store.move_layer(c.id, "bottom")
    assert [l["id"] for l in store.layers_list()][0] == c.id
    with pytest.raises(FlagError):
        store.move_layer(c.id, "sideways")
    with pytest.raises(FlagError):
        store.move_layer("l_missing", "up")

    updated = store.update_layer(
        b.id, name="Beta 2", flags={"FFlagB": "False"}, description="new", enabled=False
    )
    assert updated.name == "Beta 2" and updated.flags == {"FFlagB": "False"}
    assert updated.enabled is False and updated.description == "new"
    with pytest.raises(FlagError):
        store.update_layer(b.id, name="alpha")
    with pytest.raises(FlagError):
        store.update_layer("l_missing", name="nope")
    with pytest.raises(FlagError):
        store.toggle_layer("l_missing", True)
    with pytest.raises(FlagError):
        store.create_layer("Bad", {"not a flag": "1"})
    with pytest.raises(FlagError):
        store.create_layer("Bad2", {"FIntA": "hello"})

    toggled = store.toggle_layer(b.id)
    assert toggled.enabled is True
    toggled = store.toggle_layer(b.id)
    assert toggled.enabled is False
    assert [l["name"] for l in store.layers_list()] == ["Gamma", "Alpha", "Beta 2"]
    assert store.delete_layer(b.id) is True
    assert store.delete_layer(b.id) is False
    assert store.get_layer(b.id) is None


def test_create_layer_from_pins(store):
    store.set_pin("FFlagExample", "False")
    store.set_pin("FFlagOff", "True", enabled=False)
    layer = store.create_layer("copied", from_pins=True)
    assert layer.flags == {"FFlagExample": "False"}
    layer2 = store.create_layer("explicit", flags={"FIntExample": "5"})
    assert layer2.flags == {"FIntExample": "5"}


def test_list_flags_filters_search_and_pagination(tmp_path, config, log):
    s = FlagStore(tmp_path / "many", config, log)
    s.set_baseline(
        "PCDesktopClient",
        {f"FFlagBulk{i:03d}": "True" if i % 2 else "False" for i in range(120)}
        | {"FIntSpecial": "77"},
    )
    s.set_pin("FFlagBulk000", "False")
    s.set_pin("FFlagBulk001", "False", enabled=False)
    s.delete_flag("FFlagBulk002")
    s.create_layer("layer-one", {"FFlagBulk003": "False", "FFlagExtra": "True"})

    page = s.list_flags(page=1, per_page=25)
    assert page["total"] == 122
    assert len(page["items"]) == 25 and page["pages"] == 5
    assert page["page"] == 1
    assert [i["name"] for i in page["items"]] == sorted(
        [i["name"] for i in page["items"]], key=str.lower
    )

    last = s.list_flags(page=5, per_page=25)
    assert len(last["items"]) == 22

    pinned = s.list_flags(filter_name="pinned", per_page=50)
    assert [i["name"] for i in pinned["items"]] == ["FFlagBulk000", "FFlagBulk001"]
    disabled = s.list_flags(filter_name="disabled", per_page=50)
    assert [i["name"] for i in disabled["items"]] == ["FFlagBulk001"]
    assert [i["name"] for i in s.list_flags(filter_name="deleted")["items"]] == [
        "FFlagBulk002"
    ]
    layered = s.list_flags(filter_name="layered", per_page=50)
    assert {i["name"] for i in layered["items"]} == {"FFlagBulk003", "FFlagExtra"}
    modified = s.list_flags(filter_name="modified", per_page=50)
    names = {i["name"] for i in modified["items"]}
    assert {"FFlagBulk000", "FFlagBulk001", "FFlagBulk002", "FFlagBulk003", "FFlagExtra"} <= names
    assert "FFlagBulk010" not in names

    found = s.list_flags(query="special")
    assert [i["name"] for i in found["items"]] == ["FIntSpecial"]
    found = s.list_flags(query="77")
    assert "FIntSpecial" in {i["name"] for i in found["items"]}
    assert all("77" in (i["name"] + i["value"]) for i in found["items"])
    # Search looks at the effective pinned value, not the hidden baseline.
    found = s.list_flags(query="true", page=1, per_page=500)
    assert all("true" in (i["name"] + i["value"]).lower() for i in found["items"])
    # Unknown filter falls through to "all".
    assert s.list_flags(filter_name="bogus")["total"] == 122


def test_list_flags_multiple_channels(tmp_path, config, log):
    s = FlagStore(tmp_path / "chan", config, log)
    s.set_baseline("PCDesktopClient", {"FFlagA": "True"})
    s.set_baseline("PCDesktopClient/bucket/zflag", {"FFlagA": "False", "FFlagZ": "True"})
    assert s.channels() == ["PCDesktopClient", "PCDesktopClient/bucket/zflag"]
    res = s.list_flags(key="PCDesktopClient/bucket/zflag", page=1, per_page=10)
    assert {i["name"] for i in res["items"]} == {"FFlagA", "FFlagZ"}
    assert res["channels"] == s.channels()
    assert s.effective("PCDesktopClient/bucket/zflag")["FFlagA"] == "False"


def test_payload_is_valid_json_and_cached_until_revision_changes(store):
    payload = store.payload()
    data = json.loads(payload.decode("utf-8"))
    assert set(data) == {"applicationSettings"}
    assert data["applicationSettings"]["FFlagExample"] == "True"
    assert data["applicationSettings"]["DFIntSecondsBetweenDynamicVariableReloading"] == "1"
    assert store.payload() is payload  # cached

    store.set_pin("FFlagExample", "False")
    new_payload = store.payload()
    assert new_payload is not payload
    assert json.loads(new_payload)["applicationSettings"]["FFlagExample"] == "False"


def test_export_import_merge_and_replace(tmp_path, config, log, store):
    store.set_pin("FFlagExample", "False", enabled=False)
    store.delete_flag("FStringExample")
    store.create_layer("my layer", {"FIntExample": "5"}, description="d")
    exported = store.export_payload()
    assert exported["format"] == "fluorite"
    assert exported["pins"]["FFlagExample"] == {"value": "False", "enabled": False}
    assert exported["deleted"] == ["FStringExample"]

    # Import into a fresh store.
    other = FlagStore(tmp_path / "other", config, log)
    summary = other.import_payload(exported, merge=True)
    assert summary == {
        "imported_pins": 1,
        "imported_deleted": 1,
        "imported_layers": 1,
        "skipped": 0,
    }
    assert other.effective()["FIntExample"] == "5"
    assert other.flag_detail("FStringExample")["deleted"]
    assert other.flag_detail("FFlagExample")["pin_enabled"] is False

    # Merging again renames the duplicate layer instead of duplicating names.
    other.import_payload(exported, merge=True)
    names = [l["name"] for l in other.layers_list()]
    assert names == ["my layer", "my layer (2)"]
    assert len({l["id"] for l in other.layers_list()}) == 2

    # Replacing clears prior state.
    other.set_pin("FFlagTemporary", "True")
    other.import_payload({"pins": {"FFlagOnly": {"value": "True"}}}, merge=False)
    assert set(other.pins) == {"FFlagOnly"}
    assert other.layers_list() == []
    assert not other.deleted

    # Legacy payload with a "presets" map is accepted.
    legacy = FlagStore(tmp_path / "legacy", config, log)
    summary = legacy.import_payload(
        {"overrides": {"FFlagLegacy": True}, "presets": {"old": {"flags": {"FIntX": "2"}}}}
    )
    assert summary["imported_pins"] == 1 and summary["imported_layers"] == 1
    assert legacy.layers_list()[0]["name"] == "old"

    # Invalid payloads.
    with pytest.raises(FlagError):
        legacy.import_payload([])  # type: ignore[arg-type]
    with pytest.raises(FlagError):
        legacy.import_payload({"pins": []})
    skipped = legacy.import_payload({"pins": {"bad name": "1", "FFlagGood": "True"}})
    assert skipped["imported_pins"] == 1 and skipped["skipped"] == 1


def test_stats_and_unknown_flags(store):
    store.set_pin("FFlagNew", "True")
    store.set_pin("FFlagOff", "True", enabled=False)
    store.create_layer("a", {"FIntExample": "1"})
    stats = store.stats()
    assert stats["pins"] == 2 and stats["pins_enabled"] == 1
    assert stats["layers"] == 1 and stats["layers_enabled"] == 1
    assert stats["layer_flags"] == 1 and stats["deleted"] == 0
    assert stats["channels"]["PCDesktopClient"]["loaded"] is True

    detail = store.flag_detail("FFlagNew")
    assert detail["in_baseline"] is False and detail["source"] == "pin"
    assert detail["baseline"] is None
    missing = store.flag_detail("FFlagNothing")
    assert missing["source"] == "new" and missing["value"] == ""
    with pytest.raises(FlagError):
        store.flag_detail("bad-name")


def test_old_state_layout_migrates(tmp_path, config, log):
    data = tmp_path / "old"
    data.mkdir()
    (data / "state.json").write_text(
        json.dumps(
            {
                "overrides": {"FFlagOld": "True"},
                "deleted": ["FIntOld"],
                "presets": {"p1": {"FIntP": "3"}},
            }
        ),
        encoding="utf-8",
    )
    s = FlagStore(data, config, log)
    assert s.flag_detail("FFlagOld")["value"] == "True"
    assert s.flag_detail("FIntOld")["deleted"]
    assert s.layers_list()[0]["name"] == "p1"
    assert s.layers_list()[0]["flags"] == {"FIntP": "3"}
    # Saving after load writes the current layout.
    s.set_pin("FFlagNew", "True")
    raw = json.loads((data / "state.json").read_text(encoding="utf-8"))
    assert "pins" in raw and raw["version"] == 3 and "overrides" not in raw


def test_corrupt_state_and_baseline_are_tolerated(tmp_path, config, log):
    data = tmp_path / "corrupt"
    (data / "cache").mkdir(parents=True)
    (data / "state.json").write_text("{not json", encoding="utf-8")
    (data / "cache" / "baseline-abc.json").write_text("nope", encoding="utf-8")
    s = FlagStore(data, config, log)
    assert s.pins == {} and s.layers == []
    assert s.baseline_meta()["loaded"] is False
    assert s.effective() == {"DFIntSecondsBetweenDynamicVariableReloading": "1"}


def test_pasted_flag_text_and_json_import(tmp_path, config, log, store):
    text = parse_flag_text(
        "# comment\n// other\n; semi\nFFlagA = True\nFIntB 12\nFStringC = hello world\n"
    )
    assert text == {"FFlagA": "True", "FIntB": "12", "FStringC": "hello world"}
    with pytest.raises(FlagError):
        parse_flag_text("FFlagOnlyName")
    with pytest.raises(FlagError):
        parse_flag_text("FIntBad = nope")

    flat = parse_import_text('{"FFlagJson": false, "FIntJson": 7, "ignored": [1, 2]}')
    assert flat["kind"] == "flags" and flat["format"] == "json"
    assert flat["flags"] == {"FFlagJson": "False", "FIntJson": "7"}
    wrapped = parse_import_text('{"applicationSettings": {"FFlagWrapped": true}}')
    assert wrapped["flags"] == {"FFlagWrapped": "True"}
    flags_wrapped = parse_import_text('{"flags": {"FStringWrapped": "hi"}}')
    assert flags_wrapped["flags"] == {"FStringWrapped": "hi"}
    stack = parse_import_text('{"pins": {"FFlagPinned": {"value": "True"}}, "layers": []}')
    assert stack["kind"] == "stack"
    with pytest.raises(FlagError):
        parse_import_text("[1, 2]")
    with pytest.raises(FlagError):
        parse_import_text("{not json")
    with pytest.raises(FlagError):
        parse_import_text("   ")
    with pytest.raises(FlagError):
        parse_import_text('{"pins": []}')

    preview = inspect_import_text("FFlagOne = True\nFFlagTwo = False")
    assert preview["kind"] == "flags" and preview["count"] == 2
    assert preview["sample"][0] == {"name": "FFlagOne", "value": "True"}
    stack_preview = inspect_import_text(
        json.dumps(
            {
                "pins": {"FFlagA": "True"},
                "layers": [{"name": "fps", "flags": {"FIntA": "240"}}],
                "deleted": ["FFlagGone"],
            }
        )
    )
    assert stack_preview["kind"] == "stack"
    assert stack_preview["pins"] == 1 and stack_preview["layers"] == 1
    assert stack_preview["layer_names"] == ["fps"] and stack_preview["deleted"] == 1

    summary = store.import_flags({"FFlagNew": True, "DFIntSecondsBetweenDynamicVariableReloading": 5})
    assert summary["target"] == "pins" and summary["imported"] == 1 and summary["skipped"] == 1
    assert store.flag_detail("FFlagNew")["value"] == "True"
    with pytest.raises(FlagError):
        store.import_flags({"FFlagX": "True"}, target="bogus")
    with pytest.raises(FlagError):
        store.import_flags({}, target="pins")
    layer_summary = store.import_flags(
        {"FIntExample": 120, "FFlagLayerOnly": False},
        target="layer",
        layer_name="pasted layer",
        layer_description="from paste",
    )
    assert layer_summary["layer"]["name"] == "pasted layer"
    assert layer_summary["layer"]["flags"] == {"FIntExample": "120", "FFlagLayerOnly": "False"}
    assert store.effective()["FIntExample"] == "120"


def test_catalog_search_ranks_names_and_returns_counts(tmp_path, config, log):
    s = FlagStore(tmp_path / "catalog", config, log)
    s.set_baseline(
        "PCDesktopClient",
        {
            "FFlagLighting": "True",
            "FFlagLightingQuality": "False",
            "DFFlagMoreLighting": "True",
            "FFlagOther": "True",
        },
    )
    all_flags = s.list_flags()
    assert all_flags["catalog"] == 4
    result = s.search_catalog(query="light")
    assert result["catalog"] == 4 and result["total"] == 3
    names = [item["name"] for item in result["items"]]
    assert names[0].startswith("FFlagLighting")
    assert set(names) == {"FFlagLighting", "FFlagLightingQuality", "DFFlagMoreLighting"}
    exact = s.search_catalog(query="FFlagLighting")
    assert exact["items"][0]["name"] == "FFlagLighting" and exact["total"] == 2
    limited = s.search_catalog(query="Flag", limit=2)
    assert len(limited["items"]) == 2 and limited["total"] == 4
    empty = s.search_catalog(query="   ")
    assert empty["catalog"] == 4 and empty["items"] == [] and empty["total"] == 0
    missing = s.search_catalog(query="zzz")
    assert missing["total"] == 0 and missing["items"] == []


def test_baseline_freshness_and_payload_cache_invalidation(store):
    meta = store.baseline_meta()
    assert meta["loaded"] and meta["count"] == 4 and meta["source"] == "test"
    old_fetched = time.time() - 10
    store.set_baseline("PCDesktopClient", {"FFlagExample": "True"}, fetched_at=old_fetched)
    assert store.baseline_meta()["fetched_at"] == pytest.approx(old_fetched)
    eff = store.effective()
    assert "FIntExample" not in eff  # baseline was replaced, not merged
