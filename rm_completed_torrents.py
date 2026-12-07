#!/usr/bin/env python3
"""カレントディレクトリで動作中の rtorrent に SCGI 経由で問い合わせ、完了済みの *.torrent を確認後に削除する。"""

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import socket
import sys


def _bencode_skip(data: bytes, idx: int) -> int:
    """bencode 値の終了位置（次のバイトのインデックス）を返す。"""
    ch = data[idx:idx + 1]
    if ch == b"i":
        return data.index(b"e", idx + 1) + 1
    if ch == b"l":
        idx += 1
        while data[idx:idx + 1] != b"e":
            idx = _bencode_skip(data, idx)
        return idx + 1
    if ch == b"d":
        idx += 1
        while data[idx:idx + 1] != b"e":
            idx = _bencode_skip(data, idx)
            idx = _bencode_skip(data, idx)
        return idx + 1
    colon = data.index(b":", idx)
    length = int(data[idx:colon])
    return colon + 1 + length


def _bencode_decode(data: bytes, idx: int = 0):
    """bencode 値をデコードして (value, next_idx) を返す。"""
    ch = data[idx:idx + 1]
    if ch == b"i":
        end = data.index(b"e", idx + 1)
        return int(data[idx + 1:end]), end + 1
    if ch == b"l":
        res = []
        idx += 1
        while data[idx:idx + 1] != b"e":
            val, idx = _bencode_decode(data, idx)
            res.append(val)
        return res, idx + 1
    if ch == b"d":
        res = {}
        idx += 1
        while data[idx:idx + 1] != b"e":
            key, idx = _bencode_decode(data, idx)
            val, idx = _bencode_decode(data, idx)
            res[key] = val
        return res, idx + 1
    colon = data.index(b":", idx)
    length = int(data[idx:colon])
    start = colon + 1
    return data[start:start + length], start + length


def extract_infohash(torrent_path: str) -> str | None:
    """torrent ファイルのトップレベル辞書から info 辞書の SHA-1 infohash (大文字16進) を返す。"""
    try:
        with open(torrent_path, "rb") as f:
            data = f.read()
        if not data.startswith(b"d"):
            return None
        idx = 1
        while data[idx:idx + 1] != b"e":
            colon = data.index(b":", idx)
            k_len = int(data[idx:colon])
            k_start = colon + 1
            k_end = k_start + k_len
            key = data[k_start:k_end]
            val_start = k_end
            val_end = _bencode_skip(data, val_start)
            if key == b"info":
                return hashlib.sha1(data[val_start:val_end]).hexdigest().upper()
            idx = val_end
    except Exception:
        return None
    return None


def parse_torrent_meta(torrent_path: str) -> dict | None:
    """torrent ファイルから infohash・name・piece length・pieces・files を抽出する。"""
    try:
        with open(torrent_path, "rb") as f:
            data = f.read()
        root, _ = _bencode_decode(data, 0)
        info = root[b"info"]
        name_bytes = info[b"name"]
        piece_length = info[b"piece length"]
        pieces = info[b"pieces"]
        if b"length" in info:
            files = [(os.fsdecode(name_bytes), info[b"length"])]
        else:
            base = os.fsdecode(name_bytes)
            files = [
                (os.path.join(base, *(os.fsdecode(p) for p in f_entry[b"path"])), f_entry[b"length"])
                for f_entry in info[b"files"]
            ]
        return {
            "infohash": extract_infohash(torrent_path),
            "name": os.fsdecode(name_bytes),
            "piece_length": piece_length,
            "pieces": pieces,
            "files": files,
        }
    except Exception:
        return None


def verify_torrent_complete(meta: dict) -> bool:
    """サイズと全ピースの SHA-1 ハッシュを照合し、完了済みなら True を返す。"""
    files = meta["files"]
    pl = meta["piece_length"]
    pcs = meta["pieces"]

    if not all(os.path.isfile(p) and os.path.getsize(p) == sz for p, sz in files):
        return False

    h = hashlib.sha1()
    rem = pl
    idx = 0
    for p, sz in files:
        with open(p, "rb") as fp:
            left = sz
            while left > 0:
                ch = fp.read(min(left, rem, 1048576))
                if not ch:
                    return False
                h.update(ch)
                left -= len(ch)
                rem -= len(ch)
                if rem == 0:
                    if h.digest() != pcs[idx:idx + 20]:
                        return False
                    idx += 20
                    h = hashlib.sha1()
                    rem = pl
    if rem != pl:
        if h.digest() != pcs[idx:idx + 20]:
            return False
        idx += 20
    return idx == len(pcs)


def resolve_safe_data_target(name: str) -> str | None:
    """カレントディレクトリ直下の安全な削除対象パスを返す。"""
    if not name or name in (".", "..") or "/" in name or "\\" in name or os.sep in name:
        return None
    cwd = os.path.abspath(os.getcwd())
    target = os.path.join(cwd, name)
    if not os.path.lexists(target):
        return None
    if os.path.dirname(os.path.abspath(target)) != cwd:
        return None
    return target


def find_cwd_sockets() -> list[str]:
    """~/.cache/rtorrent-*.sock のうち、カレントディレクトリで動作中の rtorrent のソケットを返す。"""
    cwd_real = os.path.realpath(os.getcwd())
    sockets = []
    for sock_path in sorted(glob.glob(os.path.expanduser("~/.cache/rtorrent-*.sock"))):
        m = re.search(r"rtorrent-(\d+)\.sock$", sock_path)
        if not m:
            continue
        pid = m.group(1)
        try:
            proc_cwd = os.path.realpath(f"/proc/{pid}/cwd")
        except OSError:
            continue
        if proc_cwd == cwd_real:
            sockets.append(sock_path)
    return sockets


def scgi_jsonrpc(sock_path: str, method: str, params: list) -> dict:
    """UNIX ドメインソケット経由の SCGI で JSON-RPC 2.0 リクエストを送信し、レスポンス JSON を返す。"""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    headers = (
        b"CONTENT_LENGTH\x00" + str(len(body)).encode("ascii") + b"\x00"
        b"SCGI\x001\x00"
        b"REQUEST_METHOD\x00POST\x00"
        b"CONTENT_TYPE\x00application/json\x00"
    )
    frame = f"{len(headers)}:".encode("ascii") + headers + b"," + body

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(5.0)
        s.connect(sock_path)
        s.sendall(frame)
        chunks = []
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)

    raw = b"".join(chunks)
    for sep in (b"\r\n\r\n", b"\n\n"):
        if sep in raw:
            raw = raw.split(sep, 1)[1]
            break
    return json.loads(raw.decode("utf-8"))


def run_force_incomplete(torrents: list[str], auto_yes: bool) -> int:
    """-f 指定時: ハッシュ検証で完了/未完了を判定し、未完了は対象データごと削除する。"""
    completed_torrents: list[str] = []
    incomplete_items: list[tuple[str, str | None, str | None]] = []

    for t in torrents:
        meta = parse_torrent_meta(t)
        if meta is None:
            print(f"警告: 解析できないためスキップします: {t}", file=sys.stderr)
            continue
        if verify_torrent_complete(meta):
            completed_torrents.append(t)
        else:
            data_target = resolve_safe_data_target(meta["name"])
            incomplete_items.append((t, data_target, meta["infohash"]))

    if not completed_torrents and not incomplete_items:
        print("削除対象の .torrent ファイルはありません。")
        return 0

    if completed_torrents:
        print(f"削除対象の完了済み .torrent ファイル ({len(completed_torrents)}件 / .torrent のみ削除):")
        for t in completed_torrents:
            print(f"  {t}")
    if incomplete_items:
        print(f"削除対象の未完了 .torrent ファイル ({len(incomplete_items)}件 / 対象ファイル・フォルダも削除):")
        for t, data_target, _ in incomplete_items:
            if data_target:
                print(f"  {t}  (+ {os.path.basename(data_target)})")
            else:
                print(f"  {t}  (対象データなし)")

    if not auto_yes:
        try:
            ans = input("削除しますか？ [Y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nキャンセルしました。")
            return 0
        if ans not in ("", "y", "yes"):
            print("キャンセルしました。")
            return 0

    if incomplete_items:
        for sock_path in find_cwd_sockets():
            for _, _, ih in incomplete_items:
                if not ih:
                    continue
                for method in ("d.stop", "d.close"):
                    try:
                        scgi_jsonrpc(sock_path, method, [ih])
                    except Exception:
                        pass

    removed_torrents = 0
    removed_data = 0

    for t in completed_torrents:
        try:
            os.remove(t)
            removed_torrents += 1
        except OSError as e:
            print(f"削除失敗: {t}: {e}", file=sys.stderr)

    for t, data_target, _ in incomplete_items:
        if data_target:
            try:
                if os.path.islink(data_target) or os.path.isfile(data_target):
                    os.remove(data_target)
                elif os.path.isdir(data_target):
                    shutil.rmtree(data_target)
                removed_data += 1
            except OSError as e:
                print(f"データ削除失敗: {data_target}: {e}", file=sys.stderr)
        try:
            os.remove(t)
            removed_torrents += 1
        except OSError as e:
            print(f"削除失敗: {t}: {e}", file=sys.stderr)

    print(f"{removed_torrents} 件の .torrent ファイルと {removed_data} 件の未完了データを削除しました。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="カレントディレクトリで動作中の rtorrent で完了済みの *.torrent を削除する。")
    parser.add_argument("-y", "--yes", action="store_true", help="確認プロンプトを表示せずに削除する")
    parser.add_argument(
        "-f",
        "--force-incomplete",
        action="store_true",
        help="置かれている .torrent をハッシュ検証し、未完了なら対象ファイル/フォルダごと削除する（完了済みは .torrent のみ削除）",
    )
    args = parser.parse_args()

    torrents = sorted(glob.glob("*.torrent"))
    if not torrents:
        print("カレントディレクトリに .torrent ファイルはありません。")
        return 0

    if args.force_incomplete:
        return run_force_incomplete(torrents, args.yes)

    sockets = find_cwd_sockets()
    if not sockets:
        print("カレントディレクトリで動作中の rtorrent（SCGI ソケット）が見つかりません。", file=sys.stderr)
        return 1

    completed_hashes: set[str] = set()
    completed_tied: set[str] = set()
    connected = 0

    for sock_path in sockets:
        try:
            resp = scgi_jsonrpc(
                sock_path,
                "d.multicall2",
                ["", "main", "d.hash=", "d.complete=", "d.tied_to_file=", "d.name="],
            )
        except Exception:
            continue
        connected += 1
        for item in resp.get("result", []):
            if not isinstance(item, list) or len(item) < 3:
                continue
            h, complete, tied = item[0], item[1], item[2]
            if int(complete) == 1:
                if h:
                    completed_hashes.add(str(h).upper())
                if tied:
                    completed_tied.add(os.path.realpath(str(tied)))

    if connected == 0:
        print("rtorrent の SCGI ソケットに接続できませんでした。", file=sys.stderr)
        return 1

    targets = []
    for t in torrents:
        infohash = extract_infohash(t)
        if (infohash and infohash in completed_hashes) or (os.path.realpath(t) in completed_tied):
            targets.append(t)

    if not targets:
        print("削除対象の完了済み .torrent ファイルはありません。")
        return 0

    print(f"削除対象の完了済み .torrent ファイル ({len(targets)}件):")
    for t in targets:
        print(f"  {t}")

    if not args.yes:
        try:
            ans = input("削除しますか？ [Y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nキャンセルしました。")
            return 0

        if ans not in ("", "y", "yes"):
            print("キャンセルしました。")
            return 0

    removed = 0
    for t in targets:
        try:
            os.remove(t)
            removed += 1
        except OSError as e:
            print(f"削除失敗: {t}: {e}", file=sys.stderr)

    print(f"{removed} 件の .torrent ファイルを削除しました。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
