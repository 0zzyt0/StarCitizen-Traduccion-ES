#!/usr/bin/env python3
"""Prepara los archivos de una publicación de la traducción (lo usa GitHub Actions).

Subcomandos:
  latest-tag  --releases-json R --config C
      Imprime la etiqueta de la última publicación de la traducción (o nada).

  build --root traduccion --config C --out dist --releases-json R
        [--previous-manifest M] [--notes-file traduccion/NOTAS.md] [--force]
      Calcula la versión nueva (AAAA.M.D.N, siempre creciente), copia los global.ini tal cual
      (byte a byte, sin modificarlos), genera manifest.json, lo firma con la clave Ed25519 de la
      variable de entorno MANIFEST_SIGNING_KEY, comprueba la firma con la clave pública de la
      configuración y genera SHA256SUMS.txt y notas.md.
      Si nada ha cambiado respecto a la publicación anterior, no genera nada (skip=true).
      Escribe version, tag y skip en $GITHUB_OUTPUT.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

VER_RE = re.compile(r"^\d+(\.\d+){0,5}$")
PU_VERSION_RE = re.compile(rb"^Frontend_PU_Version(?:,P)?=[^\r\n]*?(\d+)\.(\d+)", re.MULTILINE)


LABEL_LINE_RE = re.compile(rb"(?:^|\n)Personal_Translation_Version(?:,P)?=([^\r\n]{0,200})")
LABEL_RE = re.compile(r"^Traducci(?:o|ó)n\s+0zzyt0\s+(LIVE|HOTFIX|PTU|EPTU|TECH-PREVIEW)\s+v(\d+(?:\.\d+){1,3})(?:\.?([a-z]))?\s*$",
                      re.IGNORECASE)


def read_label(ini: Path) -> str | None:
    """Valor de Personal_Translation_Version (p. ej. «Traduccion 0zzyt0 PTU v5.0»)."""
    m = LABEL_LINE_RE.search(ini.read_bytes().lstrip(b"\xef\xbb\xbf"))
    return m.group(1).decode("utf-8", errors="replace").strip() if m else None


def detect_game_version(ini: Path) -> str | None:
    """Versión del juego: primero la línea Personal_Translation_Version (la que verifica el mantenedor,
    «… PTU v5.0» -> «5.0»); si no está, Frontend_PU_Version («Alpha 4.10.3: …» -> «4.10»)."""
    m = LABEL_RE.match(read_label(ini) or "")
    if m:
        return m.group(2)
    m = PU_VERSION_RE.search(ini.read_bytes().lstrip(b"\xef\xbb\xbf"))
    return f"{int(m.group(1))}.{int(m.group(2))}" if m else None


def resolve_compat(value, ini: Path) -> list[str]:
    """Versión del juego compatible. Manda la línea Personal_Translation_Version (la verifica el mantenedor);
    si el archivo no la tiene, una lista explícita de compatibilidad.json; si tampoco, Frontend_PU_Version."""
    m = LABEL_RE.match(read_label(ini) or "")
    if m:
        return [m.group(2)]
    if isinstance(value, list) and value:
        return value
    v = detect_game_version(ini)
    return [v] if v else []


def vtuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


def existing_versions(releases: list, prefix: str) -> list[str]:
    out = []
    for r in releases:
        tag = (r or {}).get("tag_name") or ""
        if tag.startswith(prefix) and VER_RE.match(tag[len(prefix):]):
            out.append(tag[len(prefix):])
    return out


def latest_published(releases: list, prefix: str) -> str | None:
    best = None
    for r in releases:
        if r.get("draft"):
            continue
        tag = r.get("tag_name") or ""
        v = tag[len(prefix):] if tag.startswith(prefix) else ""
        if VER_RE.match(v) and (best is None or vtuple(v) > vtuple(best)):
            best = v
    return f"{prefix}{best}" if best else None


def next_version(existing: list[str], today: datetime | None = None) -> str:
    today = today or datetime.now(timezone.utc)
    base = (today.year, today.month, today.day)
    same_day = [vtuple(v) for v in existing if vtuple(v)[:3] == base]
    n = max((t[3] if len(t) > 3 else 0 for t in same_day), default=0) + 1
    cand = (*base, n)
    if existing:
        top = max(vtuple(v) for v in existing)
        top = top + (0,) * (4 - len(top)) if len(top) < 4 else top
        if cand <= top:
            cand = (*top[:-1], top[-1] + 1)
    return ".".join(str(x) for x in cand)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def gh_output(**kv):
    out = os.environ.get("GITHUB_OUTPUT")
    for k, v in kv.items():
        print(f"{k}={v}")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def build(a) -> int:
    config = json.loads(Path(a.config).read_text(encoding="utf-8"))
    root = Path(a.root)
    lang = config["language_folder"]
    target = f"data/Localization/{lang}/global.ini"
    compat = {}
    cf = root / "compatibilidad.json"
    if cf.is_file():
        compat = {k: v for k, v in json.loads(cf.read_text(encoding="utf-8")).items() if not k.startswith("_")}
    files = {ch: root / ch / "global.ini" for ch in config["channels"] if (root / ch / "global.ini").is_file()}
    # Canales que usan la traducción de otro (p. ej. HOTFIX = LIVE), salvo que tengan su propio archivo.
    sources = {ch: src for ch, src in (config.get("publish_channel_sources") or {}).items()
               if ch in config["channels"] and ch not in files and src in files}
    for ch, src in sources.items():
        files[ch] = files[src]
    files = {ch: files[ch] for ch in config["channels"] if ch in files}
    if not files:
        print("No hay archivos de traducción.")
        gh_output(skip="true", version="", tag="")
        return 0
    extra_sources = {"splash": "SplashScreen.png"}
    channels = {}
    extra_files: dict[str, Path] = {}
    for ch, f in files.items():
        declared = compat.get(ch, "auto")
        if ch in sources and not (isinstance(declared, list) and declared):
            declared = compat.get(sources[ch], "auto")  # misma versión del juego que su canal de origen
        gv = resolve_compat(declared, f)
        if not (isinstance(declared, list) and declared):
            print(f"::warning::{ch}: versión del juego sin confirmar en compatibilidad.json; se usa la detectada en "
                  f"Frontend_PU_Version ({', '.join(gv) or 'ninguna'}), que CIG no siempre actualiza.")
        print(f"{ch}: versiones del juego compatibles -> {', '.join(gv) or 'sin declarar'}")
        channels[ch] = {"asset": f"global_{ch}.ini", "size": f.stat().st_size, "sha256": sha256(f),
                        "target": target, "game_versions": gv}
        label = read_label(f)
        if label:
            channels[ch]["label"] = label[:120]
        for ex_id, fname in extra_sources.items():
            ep = root / ch / fname  # la pantalla de carga es siempre la propia del canal (HOTFIX tiene la suya)
            ex_target = config.get("extra_targets", {}).get(ex_id)
            if ep.is_file() and ex_target:
                name = f"{ex_id}_{ch}.png"
                extra_files[name] = ep
                channels[ch].setdefault("extras", {})[ex_id] = {
                    "asset": name, "size": ep.stat().st_size, "sha256": sha256(ep), "target": ex_target}

    releases = json.loads(Path(a.releases_json).read_text(encoding="utf-8")) if a.releases_json else []
    prefix = config["translation_tag_prefix"]
    prev = None
    if a.previous_manifest and Path(a.previous_manifest).is_file():
        try:
            prev = json.loads(Path(a.previous_manifest).read_text(encoding="utf-8"))
        except ValueError:
            prev = None
    if prev and not a.force:
        def fingerprint(chs):
            return {ch: (e["sha256"], tuple(e.get("game_versions", [])),
                         tuple(sorted((k, x["sha256"]) for k, x in (e.get("extras") or {}).items())))
                    for ch, e in chs.items()}
        same, now = fingerprint(prev.get("channels", {})), fingerprint(channels)
        if same == now:
            print("Los archivos no han cambiado desde la última publicación; no se publica nada.")
            gh_output(skip="true", version="", tag="")
            return 0

    version = next_version(existing_versions(releases, prefix))
    notes = ""
    if a.notes_file and Path(a.notes_file).is_file():
        notes = Path(a.notes_file).read_text(encoding="utf-8").strip()
    manifest = {
        "schema": 1,
        "translation_version": version,
        "published_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "min_app_version": config.get("min_app_version_for_payload", "1.0.0"),
        "language_folder": lang,
        "notes": notes[:4000],
        "channels": channels,
    }
    out = Path(a.out)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    for ch, f in files.items():
        shutil.copyfile(f, out / f"global_{ch}.ini")  # copia exacta, sin tocar el contenido
        if sha256(out / f"global_{ch}.ini") != channels[ch]["sha256"]:
            print(f"::error::La copia de {ch} no coincide con el original.")
            return 1
    for name, ep in extra_files.items():
        shutil.copyfile(ep, out / name)
    raw = json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8")
    (out / "manifest.json").write_bytes(raw)

    key = os.environ.get("MANIFEST_SIGNING_KEY", "").strip()
    if key:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

        priv = Ed25519PrivateKey.from_private_bytes(base64.b64decode(key, validate=True))
        sig = priv.sign(raw)
        pub_cfg = config.get("signing_public_key", "")
        if pub_cfg:
            try:
                Ed25519PublicKey.from_public_bytes(base64.b64decode(pub_cfg)).verify(sig, raw)
            except Exception:  # noqa: BLE001
                print("::error::La clave MANIFEST_SIGNING_KEY no corresponde con signing_public_key de "
                      "config/app_config.json. Los jugadores rechazarían esta publicación.")
                return 1
        (out / "manifest.json.sig").write_bytes(base64.b64encode(sig) + b"\n")
    elif config.get("require_signature", True):
        print("::error::Falta el secreto MANIFEST_SIGNING_KEY en el repositorio (Settings → Secrets and variables "
              "→ Actions). Sin firma los jugadores no instalarán la publicación.")
        return 1

    sums = [f"{sha256(p)}  {p.name}" for p in sorted(out.iterdir())]
    (out / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
    lines = [f"Traducción al español de Star Citizen — versión {version}", ""]
    if notes:
        lines += [notes, ""]
    lines.append("| Canal | Versión de la traducción | Versiones del juego | Entradas | SHA-256 |")
    lines.append("|---|---|---|---|---|")
    for ch, f in files.items():
        n = sum(1 for line in f.read_bytes().split(b"\n") if b"=" in line)
        gv = ", ".join(channels[ch]["game_versions"]) or "sin declarar"
        alias = f" (misma que {sources[ch]})" if ch in sources else ""
        etiqueta = channels[ch].get("label", "—")
        lines.append(f"| {ch}{alias} | {etiqueta} | {gv} | {n} | `{channels[ch]['sha256'][:16]}…` |")
    if extra_files:
        lines += ["", "Incluye la pantalla de carga de Easy Anti-Cheat de cada canal (indica que la traducción "
                      "está instalada). El gestor guarda la original y la restaura al desinstalar."]
    lines += ["", "Esta publicación la instala y actualiza automáticamente el gestor "
                  "(StarCitizen_Traduccion_ES_Setup.exe). No hace falta descargar estos archivos a mano."]
    (out.parent / "notas.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    gh_output(skip="false", version=version, tag=f"{prefix}{version}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    lt = sub.add_parser("latest-tag")
    lt.add_argument("--releases-json", required=True)
    lt.add_argument("--config", default="config/app_config.json")
    b = sub.add_parser("build")
    b.add_argument("--root", default="traduccion")
    b.add_argument("--config", default="config/app_config.json")
    b.add_argument("--out", default="dist")
    b.add_argument("--releases-json")
    b.add_argument("--previous-manifest")
    b.add_argument("--notes-file")
    b.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "latest-tag":
        config = json.loads(Path(a.config).read_text(encoding="utf-8"))
        releases = json.loads(Path(a.releases_json).read_text(encoding="utf-8"))
        tag = latest_published(releases, config["translation_tag_prefix"])
        print(tag or "")
        return 0
    return build(a)


if __name__ == "__main__":
    sys.exit(main())
