import json
import shutil
import subprocess
from pathlib import Path

import pytest

from character_factory import web_catalog as wc
from character_factory.errors import FactoryError

from .conftest import FIX

HEAD = (FIX / "web_head/src/data/characters.ts").read_text(encoding="utf-8")
VPS = (FIX / "web_vps/src/data/characters.ts").read_text(encoding="utf-8")
CH = {
    "id": "zed", "slug": "zed", "name": "Zed", "age": 29,
    "description": {"en": 'She said "hi" {not a brace} ]', "tr": "Türkçe açıklama çş ğ ı"},
    "personality": {"en": "Calm.", "tr": "Sakin."},
    "tags": ["slim", "elegant"],
    "openingMessage": {"en": "Hi", "tr": "Selam"},
    "isActive": True, "isNew": True,
}


@pytest.mark.parametrize("text", [HEAD, VPS], ids=["repo-head", "vps-attachment"])
def test_parses_real_catalogs(text):
    entries = wc.list_entries(text)
    assert len(entries) >= 12 and all(e.id == e.slug and e.is_active is not None for e in entries)
    assert wc.parse_tag_groups(text)["appearance"][0] == "redhead"
    fields = wc.parse_type_fields(text)
    assert fields["age"].optional is False and fields["role"].optional is True and "isNew" not in fields


@pytest.mark.parametrize("text", [HEAD, VPS], ids=["repo-head", "vps-attachment"])
def test_insert_keeps_everything_else_and_is_found_again(text):
    new = wc.insert_entry(text, wc.render_entry(CH))
    old_entries = [text[e.start:e.end] for e in wc.list_entries(text)]
    new_entries = wc.list_entries(new)
    assert [new[e.start:e.end] for e in new_entries[:-1]] == old_entries
    assert new_entries[-1].id == "zed" and new_entries[-1].is_active is True
    assert 'She said \\"hi\\" {not a brace} ]' in new  # brackets inside strings did not confuse the scanner
    assert new.count("isNew: true") == 1


def test_remove_entry_roundtrip():
    new = wc.insert_entry(HEAD, wc.render_entry(CH))
    back = wc.remove_entry(new, "zed")
    assert [e.id for e in wc.list_entries(back)] == [e.id for e in wc.list_entries(HEAD)]
    middle = wc.remove_entry(HEAD, "elena")
    assert "elena" not in [e.id for e in wc.list_entries(middle)] and len(wc.list_entries(middle)) == len(wc.list_entries(HEAD)) - 1


def test_set_bool_field_flips_only_that_entry():
    off = wc.set_bool_field(HEAD, "defne", "isActive", False)
    assert wc.entry_flag(off, "defne", "isActive") is False
    assert wc.entry_flag(off, "elena", "isActive") is True
    on = wc.set_bool_field(off, "defne", "isActive", True)
    assert on == HEAD
    with pytest.raises(FactoryError):
        wc.set_bool_field(HEAD, "nobody", "isActive", False)


def test_add_tag_and_group():
    new = wc.add_tag(HEAD, "personality", "bookworm")
    assert wc.parse_tag_groups(new)["personality"][-1] == "bookworm"
    assert wc.add_tag(new, "personality", "bookworm") == new  # idempotent
    grouped = wc.add_group(new, "vibe", [])
    assert "vibe" in wc.parse_tag_groups(grouped)
    grouped = wc.add_tag(grouped, "vibe", "cozy")
    assert wc.parse_tag_groups(grouped)["vibe"] == ["cozy"]
    # existing groups untouched
    for g, tags in wc.parse_tag_groups(HEAD).items():
        assert wc.parse_tag_groups(grouped)[g][: len(tags)] == tags
    with pytest.raises(FactoryError):
        wc.add_tag(HEAD, "nope", "x")


def test_inline_arrays_supported():
    text = 'export const TAG_GROUPS = {\n  a: ["x", "y"],\n} as const;\n'
    assert wc.parse_tag_groups(wc.add_tag(text, "a", "z"))["a"] == ["x", "y", "z"]


def test_is_new_type_patch_is_idempotent_and_minimal():
    patched = wc.ensure_is_new_in_type(HEAD)
    assert wc.parse_type_fields(patched)["isNew"].optional is True
    assert wc.ensure_is_new_in_type(patched) == patched
    assert len(patched.splitlines()) == len(HEAD.splitlines()) + 1


def test_unbalanced_catalog_is_an_error_not_a_guess():
    with pytest.raises(Exception):
        wc.list_entries("export const CHARACTERS: X[] = [ { id: 'a',")
    with pytest.raises(FactoryError):
        wc.list_entries("const nothing = 1;")


def test_messages_roundtrip_and_label_addition_never_changes_existing():
    for lang in ("en", "tr"):
        text = (FIX / f"web_head/src/messages/{lang}.json").read_text(encoding="utf-8")
        assert wc.messages_are_canonical(text)
        data = wc.load_messages(text)
        new = wc.add_labels(data, {"bookworm": "B", "slim": "CHANGED"}, {"vibe": "V"})
        assert new["characters"]["list"]["tags"]["slim"] == data["characters"]["list"]["tags"]["slim"]  # not overwritten
        assert new["characters"]["list"]["tags"]["bookworm"] == "B" and new["characters"]["list"]["groups"]["vibe"] == "V"
        out = wc.dump_messages(text, new)
        diff_keys = set(json.loads(out)["characters"]["list"]["tags"]) - set(data["characters"]["list"]["tags"])
        assert diff_keys == {"bookworm"}
        assert out.endswith("\n") == text.endswith("\n")


def test_non_canonical_json_is_detected():
    assert not wc.messages_are_canonical('{"a":   1}')


# ---- the real TypeScript compiler on the result (skipped when tsc is not installed)
TSC = shutil.which("tsc")


def run_tsc(root: Path, files: list[str]) -> subprocess.CompletedProcess:
    (root / "tsconfig.json").write_text(json.dumps({
        "compilerOptions": {"strict": True, "noEmit": True, "skipLibCheck": True, "target": "ES2017", "module": "esnext",
                            "moduleResolution": "bundler", "paths": {"@/*": ["./src/*"]}},
        "files": files}))
    return subprocess.run([TSC, "-p", str(root)], capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(TSC is None, reason="tsc not installed")
@pytest.mark.parametrize("fixture", ["web_head", "web_vps"])
def test_typescript_accepts_generated_entry_with_isnew(tmp_path, fixture):
    root = tmp_path / "w"
    shutil.copytree(FIX / fixture, root)
    path = root / "src/data/characters.ts"
    text = path.read_text(encoding="utf-8")
    text = wc.ensure_is_new_in_type(text)
    text = wc.add_tag(text, "personality", "bookworm")
    text = wc.insert_entry(text, wc.render_entry({**CH, "tags": ["slim", "bookworm"]}))
    path.write_text(text, encoding="utf-8")
    res = run_tsc(root, ["src/data/characters.ts"])
    assert res.returncode == 0, res.stdout + res.stderr


@pytest.mark.skipif(TSC is None, reason="tsc not installed")
def test_typescript_would_reject_isnew_without_type_patch_and_undeclared_tags(tmp_path):
    """Proves the type patch and tag registration are really needed (the compiler is the judge)."""
    root = tmp_path / "w"
    shutil.copytree(FIX / "web_head", root)
    path = root / "src/data/characters.ts"
    path.write_text(wc.insert_entry(path.read_text(encoding="utf-8"), wc.render_entry(CH)), encoding="utf-8")
    assert run_tsc(root, ["src/data/characters.ts"]).returncode != 0  # isNew not in type
    path.write_text(wc.insert_entry(wc.ensure_is_new_in_type(HEAD), wc.render_entry({**CH, "tags": ["undeclared-tag"]})), encoding="utf-8")
    assert run_tsc(root, ["src/data/characters.ts"]).returncode != 0  # tag not in TAG_GROUPS


@pytest.mark.skipif(TSC is None, reason="tsc not installed")
def test_typescript_accepts_site_files_after_full_create(tmp_path, env, cfg, raw):
    """Run the whole create flow, then compile the real web files it produced (site + filter config)."""
    from character_factory.create import create_character
    create_character(env, raw)
    res = run_tsc(cfg.web_dir, ["src/data/characters.ts", "src/lib/characterConfig.ts"])
    assert res.returncode == 0, res.stdout + res.stderr
