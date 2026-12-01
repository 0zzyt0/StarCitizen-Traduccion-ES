"""Línea Personal_Translation_Version con letra de revisión opcional (p. ej. «PTU v5.0.a»)."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import build_release  # noqa: E402
import validate_translation  # noqa: E402
from sctrad.version_line import parse_label, short  # noqa: E402


def test_parse_label_sin_y_con_revision():
    assert parse_label("Traduccion 0zzyt0 PTU v5.0") == ("PTU", "5.0")
    assert parse_label("Traduccion 0zzyt0 PTU v5.0.a") == ("PTU", "5.0.a")
    assert parse_label("Traducción 0zzyt0 LIVE v4.10b") == ("LIVE", "4.10.b")
    assert short("Traduccion 0zzyt0 PTU v5.0.a") == "PTU v5.0.a"
    assert parse_label("Traduccion 0zzyt0 PTU v5.0.ab") is None


def test_revision_no_cambia_la_version_del_juego(tmp_path):
    ini = tmp_path / "global.ini"
    ini.write_bytes(b"\xef\xbb\xbfA=1\r\nPersonal_Translation_Version=Traduccion 0zzyt0 PTU v5.0.a\r\n")
    assert build_release.detect_game_version(ini) == "5.0"
    assert build_release.resolve_compat(None, ini) == ["5.0"]
    m = validate_translation.LABEL_RE.match("Traduccion 0zzyt0 PTU v5.0.a")
    assert m and m.group(1) == "PTU" and m.group(2) == "5.0" and m.group(3) == "a"
