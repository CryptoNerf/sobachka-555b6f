#!/usr/bin/env python3
"""Готовит папку для хостинга: звуки, манифест, подпись и (по желанию) прошивку.

Пример:
  python tools/publish.py --sounds my_sounds --out site
  python tools/publish.py --sounds my_sounds --out site --song-bitrate 40 --sync-hours 12

Папка --sounds:
  my_sounds/
    01 привет.ogg          фразы — прямо в папке, кодируются в --bitrate (32 кбит/с)
    03 спокойной ночи.m4a
    песни/                 песни — в подпапке «песни» (или «songs»),
      02 наша песня.mp3    кодируются в --song-bitrate (40 кбит/с)
  Порядок проигрывания — по номерам в начале имён, общий для фраз и песен.

Что делает:
  1. Берёт все аудиофайлы (mp3, m4a, ogg/opus из Telegram, wav, …).
  2. Перекодирует в MP3 моно 22 050 Гц и выравнивает громкость.
  3. Кладёт их в site/sounds/ под именами по хешу содержимого.
  4. Пишет site/manifest.txt (со звуками и удалёнными настройками)
     и подписывает его закрытым ключом -> site/manifest.txt.sig.
Потом папку site/ целиком выкладываешь на хостинг (например, в GitHub Pages).
Чтобы убрать звук — удали файл из --sounds и запусти скрипт снова.

Удалённые настройки (без перепрошивки, применяются при следующей проверке):
  --volume 0..100          громкость
  --sync-hours N           как часто проверять обновления (по умолчанию раз в 24 ч)
  --retry-hours N          через сколько повторить после неудачи (по умолчанию 6 ч)
  --announce on|off        играть ли новый звук первым, с позывным
  --moved АДРЕС            манифест переезжает на новый адрес (см. README)
Настройка, которую не указал, возвращается к значению по умолчанию.
"""
import argparse
import base64
import hashlib
import re
import shutil
import subprocess
import sys
import json
import tempfile
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parent.parent
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".flac", ".webm", ".mp4", ".amr", ".wma",
             ".caf", ".aif", ".aiff", ".mov", ".qta"}
# Совпадает с разделом spiffs в sobachka/partitions.csv (0x270000) с запасом на служебные данные LittleFS.
DEFAULT_CAPACITY = 0x270000 - 96 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024  # MAX_SOUND_BYTES в config.h
SONG_DIRS = {"песни", "songs"}
BITRATES = [24, 32, 40, 48, 64]


def natural_key(path: Path):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path.name)]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_title(stem: str) -> str:
    title = re.sub(r"[\r\n\t]+", " ", stem).strip()
    # Убираем ведущие номера вроде «01_» или «002 - », которыми задают порядок.
    title = re.sub(r"^\d+[\s_.\-]+", "", title) or title
    return title[:60]


def convert(src: Path, dst: Path, bitrate: int, normalize: bool) -> None:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vn",
           "-ac", "1", "-ar", "22050"]
    if normalize:
        cmd += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    # compression_level 0 — самый тщательный (медленный) режим LAME: лучше звук при том же размере.
    cmd += ["-codec:a", "libmp3lame", "-b:a", f"{bitrate}k", "-compression_level", "0",
            "-map_metadata", "-1", "-id3v2_version", "0", "-write_xing", "0", str(dst)]
    subprocess.run(cmd, check=True)


def ready_bitrate(src: Path, limit: int):
    """Битрейт (кбит/с), если файл уже в формате собачки и его не нужно пережимать, иначе None."""
    if src.suffix.lower() != ".mp3" or src.read_bytes()[:3] == b"ID3":
        return None
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                        "stream=codec_name,sample_rate,channels,bit_rate", "-of", "json", str(src)],
                       capture_output=True, text=True)
    try:
        st = json.loads(r.stdout)["streams"][0]
        kbps = round(int(st["bit_rate"]) / 1000)
        ok = (st["codec_name"], int(st["sample_rate"]), st["channels"]) == ("mp3", 22050, 1)
    except (ValueError, KeyError, IndexError):
        return None
    return kbps if ok and 8 <= kbps <= limit else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sounds", required=True, help="папка с исходными звуками")
    ap.add_argument("--out", default=str(ROOT / "site"), help="папка для хостинга")
    ap.add_argument("--key", default=str(ROOT / "keys" / "private_key.pem"))
    ap.add_argument("--bitrate", type=int, default=32, choices=BITRATES, help="битрейт фраз, кбит/с")
    ap.add_argument("--song-bitrate", type=int, default=40, choices=BITRATES, help="битрейт песен, кбит/с")
    ap.add_argument("--volume", type=int, help="громкость 0..100 (по умолчанию не меняется)")
    ap.add_argument("--sync-hours", type=int, help="проверять обновления раз в N часов (1..720)")
    ap.add_argument("--retry-hours", type=int, help="после неудачи повторить через N часов (1..168)")
    ap.add_argument("--announce", choices=["on", "off"], help="новый звук — первым, с позывным")
    ap.add_argument("--moved", help="новый адрес манифеста, https://...")
    ap.add_argument("--no-normalize", action="store_true", help="не выравнивать громкость")
    ap.add_argument("--firmware", help="прошивка .bin для обновления по воздуху (только если OTA_ENABLED 1)")
    ap.add_argument("--fw-version", type=int, help="версия этой прошивки (FW_VERSION из config.h)")
    ap.add_argument("--capacity", type=int, default=DEFAULT_CAPACITY, help="сколько байт помещается в собачку")
    args = ap.parse_args()

    if shutil.which("ffmpeg") is None:
        print("Нужен ffmpeg: https://ffmpeg.org/download.html (на Mac: brew install ffmpeg)", file=sys.stderr)
        return 1
    key_path = Path(args.key)
    if not key_path.exists():
        print(f"Нет закрытого ключа {key_path}. Сначала: python tools/keygen.py", file=sys.stderr)
        return 1
    if args.volume is not None and not 0 <= args.volume <= 100:
        print("--volume должна быть 0..100", file=sys.stderr)
        return 1
    if bool(args.firmware) != bool(args.fw_version):
        print("--firmware и --fw-version указываются вместе", file=sys.stderr)
        return 1
    if args.sync_hours is not None and not 1 <= args.sync_hours <= 720:
        print("--sync-hours должно быть 1..720", file=sys.stderr)
        return 1
    if args.retry_hours is not None and not 1 <= args.retry_hours <= 168:
        print("--retry-hours должно быть 1..168", file=sys.stderr)
        return 1
    if args.moved and not re.fullmatch(r"https?://[^\s/\"\\][^\s\"\\]{0,240}", args.moved):
        print("--moved: нужен полный адрес вида https://имя.github.io/папка/manifest.txt", file=sys.stderr)
        return 1

    src_dir = Path(args.sounds)
    out = Path(args.out)
    sounds_out = out / "sounds"
    sounds_out.mkdir(parents=True, exist_ok=True)
    cache = src_dir.parent / ".sobachka-cache"
    cache.mkdir(exist_ok=True)

    def audio_in(folder: Path):
        found = []
        for p in folder.iterdir():
            if not p.is_file() or p.name.startswith("."):
                continue
            if p.suffix.lower() in AUDIO_EXT:
                found.append(p)
            else:
                print(f"Пропускаю {p.name}: не похоже на аудио")
        return found

    # (исходник, песня ли) — фразы из корня, песни из подпапки «песни»/«songs».
    sources = [(p, False) for p in audio_in(src_dir)]
    for sub in src_dir.iterdir():
        if sub.is_dir() and sub.name.lower() in SONG_DIRS:
            sources += [(p, True) for p in audio_in(sub)]
    sources.sort(key=lambda item: natural_key(item[0]))
    if not sources:
        print(f"В {src_dir} нет аудиофайлов", file=sys.stderr)
        return 1
    if len(sources) > 64:
        print("Больше 64 звуков собачка не примет", file=sys.stderr)
        return 1

    entries = []
    index = []  # какой исходник во что превратился — для tools/restore_cache.py
    total = 0
    total_seconds = 0.0
    for src, is_song in sources:
        bitrate = args.song_bitrate if is_song else args.bitrate
        # Кэш по содержимому исходника и настройкам: повторная публикация не
        # перекодирует файлы, и их хеши не меняются — собачка не качает их заново.
        tag = hashlib.sha256(src.read_bytes()).hexdigest()[:16] + f"-{bitrate}-{int(not args.no_normalize)}-q0"
        cached = cache / f"{tag}.mp3"
        ready = ready_bitrate(src, bitrate)
        if ready:  # уже пережат раньше: берём как есть, чтобы не терять качество
            bitrate = ready
            cached = src
        elif not cached.exists():
            with tempfile.TemporaryDirectory() as tmp:
                tmp_mp3 = Path(tmp) / "out.mp3"
                convert(src, tmp_mp3, bitrate, not args.no_normalize)
                shutil.copyfile(tmp_mp3, cached)
        size = cached.stat().st_size
        if size > MAX_FILE_BYTES:
            print(f"{src.name}: {size // 1024} КБ — слишком длинный для одного файла (максимум 4 МБ)", file=sys.stderr)
            return 1
        digest = sha256_file(cached)
        name = digest[:12] + ".mp3"
        shutil.copyfile(cached, sounds_out / name)
        if not ready:
            index.append(f"{tag} {name}")
        total += size
        seconds = size * 8 / (bitrate * 1000)
        total_seconds += seconds
        entries.append((digest, size, name, clean_title(src.stem), is_song, bitrate, seconds))

    wanted = {e[2] for e in entries}
    for stale in sounds_out.glob("*.mp3"):
        if stale.name not in wanted:
            stale.unlink()

    lines = ["sobachka-manifest 1", f"version {int(time.time())}"]
    if args.volume is not None:
        lines.append(f"volume {args.volume}")
    if args.sync_hours is not None:
        lines.append(f"sync-hours {args.sync_hours}")
    if args.retry_hours is not None:
        lines.append(f"retry-hours {args.retry_hours}")
    if args.announce:
        lines.append(f"announce {args.announce}")
    if args.moved:
        lines.append(f"moved {args.moved}")
    for digest, size, name, title, *_ in entries:
        lines.append(f"sound {digest} {size} {name} {title}".rstrip())

    fw_dir = out / "firmware"
    if fw_dir.exists():
        shutil.rmtree(fw_dir)
    if args.firmware:
        fw_src = Path(args.firmware)
        fw_dir.mkdir(parents=True)
        fw_name = f"sobachka-v{args.fw_version}.bin"
        shutil.copyfile(fw_src, fw_dir / fw_name)
        lines.append(f"firmware {args.fw_version} {sha256_file(fw_src)} {fw_src.stat().st_size} firmware/{fw_name}")

    text = "\n".join(lines) + "\n"
    data = text.encode("utf-8")
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        print("Ключ должен быть ECDSA P-256 (создаётся tools/keygen.py)", file=sys.stderr)
        return 1
    signature = key.sign(data, ec.ECDSA(hashes.SHA256()))
    key.public_key().verify(signature, data, ec.ECDSA(hashes.SHA256()))  # самопроверка

    (out / "cache-index.txt").write_text("".join(line + "\n" for line in index), encoding="ascii")
    (out / "manifest.txt").write_bytes(data)
    (out / "manifest.txt.sig").write_text(base64.b64encode(signature).decode() + "\n", encoding="ascii")
    (out / ".nojekyll").write_text("", encoding="ascii")  # чтобы GitHub Pages отдавал файлы как есть

    print(f"Готово: {out}/")
    for i, (_, size, name, title, is_song, bitrate, seconds) in enumerate(entries, 1):
        kind = "песня" if is_song else "фраза"
        print(f"  {i:2}. {title or name}  — {kind}, {int(seconds) // 60}:{int(seconds) % 60:02d}, "
              f"{bitrate} кбит/с, {size // 1024} КБ")
    free = args.capacity - total
    print(f"Всего {total // 1024} КБ ≈ {int(total_seconds) // 60}:{int(total_seconds) % 60:02d} "
          f"из ~{args.capacity // 1024} КБ, свободно ~{max(free, 0) // 1024} КБ")
    if total > args.capacity:
        print("ВНИМАНИЕ: не поместится в собачку! Убери часть звуков или снизь "
              "--song-bitrate / --bitrate.", file=sys.stderr)
        return 2
    if args.moved:
        print(f"Манифест переезжает на {args.moved}. Выложи этот же сайт и туда, и сюда (см. README).")
    if args.firmware:
        print(f"Прошивка v{args.fw_version} включена в манифест.")
    print("Теперь выложи содержимое папки на хостинг.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
