#!/usr/bin/env python3
"""
给 Android 模拟器系统镜像里的 vendor 分区打补丁：
在 /usr/keylayout/qwerty.kl 中加入 CTRL_LEFT(29) 和 META_LEFT(125) 映射。

背景：Android 12 arm64 模拟器镜像的 qwerty.kl 只映射了 Shift/Alt，没有 Ctrl。
macOS 上按 ⌘V 时模拟器发给 guest 的是 KEY_LEFTCTRL+V，Ctrl 查不到映射被丢弃，
于是粘贴变成输入字母 v。把 Ctrl/Meta 补进 vendor 的 qwerty.kl 后，
即使 Wipe Data / 新建 AVD 也有效（不依赖 /data 里的 IDC 覆盖）。

注意镜像布局（踩过的坑）：
- SDK 里同时有 vendor.img 和 system.img。DynamicPartition=on 时，guest 的 /vendor
  实际来自 system.img 里 super 分区的 vendor 逻辑分区（dm 的 slave 是 vda2），
  vendor.img（vde1）虽然被内核看见，却没有被挂载。所以真正要改的是 system.img
  里 super → vendor 的 ext4，而不是根目录的 vendor.img。
- 脚本会自动判断：GPT 有 super 分区就解析 LP metadata 找 vendor 逻辑分区；
  否则退回直接找 GPT 的 vendor 分区。

原理：
- vendor ext4 分区里的 qwerty.kl 2430 字节，占 1 个 4 KiB 块。
- 为了避免改 inode/size/校验和，补丁内容严格保持 2430 字节：
  插入两行 key 映射，同时把顶部一行注释改短相同的字节数。
- 只覆写那一个数据块，不触碰目录、inode、位图、LP metadata，所以无需处理
  metadata_csum；单一 seek+write 也不会影响块外字节。

用法：
  python3 patch_vendor_keylayout.py --dry-run
  python3 patch_vendor_keylayout.py --apply --backup    # 建议先备份
  python3 patch_vendor_keylayout.py --restore backup/system.img.orig

风险：修改的是 SDK 共享系统镜像，所有用该镜像的 AVD 都会变；
      sdkmanager 更新 system-images 包会覆盖掉，需要重打。
"""
import argparse
import hashlib
import os
import re
import shutil
import struct
import sys
import tempfile
import stat

DEFAULT_IMG = os.path.expanduser(
    "~/Library/Android/sdk/system-images/android-31/default/arm64-v8a/system.img"
)
TARGET = b"/usr/keylayout/qwerty.kl"

INSERT_AFTER = b"key 54    SHIFT_RIGHT\n"
COMMENT_LINE = (
    b"# This file is no longer used as the platform's default keyboard layout.\n"
)
NEW_COMMENT = b"# Patched: CTRL/META added."


def parse_gpt(img):
    """返回 {分区名: (起始字节偏移, 字节长度)}。"""
    with open(img, "rb") as f:
        f.seek(512)
        hdr = f.read(92)
        if hdr[:8] != b"EFI PART":
            return {}
        if len(hdr) != 92:
            raise SystemExit("GPT header 不完整")
        image_size = os.fstat(f.fileno()).st_size
        part_lba = struct.unpack_from("<Q", hdr, 72)[0]
        num = struct.unpack_from("<I", hdr, 80)[0]
        esz = struct.unpack_from("<I", hdr, 84)[0]
        if esz < 128 or esz > 4096 or esz % 128 or num * esz > 64 * 1024 * 1024 or part_lba * 512 + num * esz > image_size:
            raise SystemExit("GPT 分区表大小或边界不合法")
        f.seek(part_lba * 512)
        parts = {}
        for _ in range(num):
            e = f.read(esz)
            if e[:16] == b"\0" * 16:
                continue
            first_lba, last_lba = struct.unpack_from("<QQ", e, 32)
            if first_lba > last_lba or (last_lba + 1) * 512 > image_size:
                raise SystemExit("GPT 分区超出镜像边界")
            try:
                name = e[56:128].decode("utf-16le").rstrip("\0")
            except UnicodeDecodeError:
                raise SystemExit("GPT 分区名称编码损坏")
            if name in parts:
                raise SystemExit("GPT 分区名称重复，不能确定目标")
            parts[name] = (first_lba * 512, (last_lba - first_lba + 1) * 512)
        return parts


def find_super_vendor_region(img, super_off, super_size=None):
    """在 super 分区里找 vendor 逻辑分区（LP metadata），返回 (字节偏移, 字节长度)。"""
    header_magic = b"\x30\x50\x4c\x41"  # 0x414C5030
    with open(img, "rb") as f:
        image_size = os.fstat(f.fileno()).st_size
        super_size = image_size - super_off if super_size is None else super_size
        if super_off < 0 or super_size <= 0 or super_off + super_size > image_size:
            raise SystemExit("super 分区边界不合法")
        super_end = super_off + super_size
        f.seek(super_off)
        head = f.read(min(64 * 1024, super_size))
        pos = head.find(header_magic)
        if pos < 0:
            raise SystemExit("super 里找不到 LP metadata header")
        meta = super_off + pos
        f.seek(meta)
        h = f.read(128)
        if len(h) != 128 or meta + 128 > super_end:
            raise SystemExit("LP header 不完整")
        magic, major, minor, hsize = struct.unpack_from("<IHHI", h, 0)
        if major != 10 or minor > 2 or hsize != (256 if minor >= 2 else 128) or meta + hsize > super_end:
            raise SystemExit("不支持该 LP header 版本或大小")
        f.seek(meta)
        h = f.read(hsize)
        expected_hash = h[12:44]
        if hashlib.sha256(h[:12] + bytes(32) + h[44:]).digest() != expected_hash:
            raise SystemExit("LP header 校验和不匹配")
        if magic != 0x414C5030:
            raise SystemExit("LP header magic 不对: %#x" % magic)
        poff, pnum, pesz = struct.unpack_from("<III", h, 80)
        eoff, enum, eesz = struct.unpack_from("<III", h, 92)
        table_size = struct.unpack_from("<I", h, 44)[0]
        tables = meta + hsize
        if table_size > 64 * 1024 * 1024 or tables + table_size > super_end:
            raise SystemExit("LP tables 超出分区边界或大小限制")
        f.seek(tables)
        table_data = f.read(table_size)
        if hashlib.sha256(table_data).digest() != h[48:80]:
            raise SystemExit("LP tables 校验和不匹配")
        def table(offset, count, entry_size, minimum):
            if entry_size < minimum or offset + count * entry_size > table_size:
                raise SystemExit("LP 表记录大小或边界不合法")
            return table_data[offset:offset + count * entry_size]
        ptab = table(poff, pnum, pesz, 52)
        etab = table(eoff, enum, eesz, 24)
        boff, bnum, besz = struct.unpack_from("<III", h, 116)
        btab = table(boff, bnum, besz, 64)
        if bnum < 1:
            raise SystemExit("LP 缺少 block device 表")
        first_sector = struct.unpack_from("<Q", btab, 0)[0]
        device_size = struct.unpack_from("<Q", btab, 16)[0]
        if device_size > super_size or first_sector * 512 < pos + hsize + table_size:
            raise SystemExit("LP block device 布局与 super 边界不一致")
        for i in range(pnum):
            e = ptab[i * pesz:(i + 1) * pesz]
            name = e[:36].split(b"\0")[0]
            if name != b"vendor":
                continue
            _attrs, first_extent, num_extents, _group = struct.unpack_from(
                "<IIII", e, 36
            )
            if num_extents != 1:
                raise SystemExit("vendor 有 %d 个 extent，脚本只处理单 extent" % num_extents)
            if first_extent >= enum:
                raise SystemExit("vendor extent 索引超出表范围")
            if _attrs & ~1:
                raise SystemExit("不支持带槽位、快照或禁用标记的 vendor 分区")
            x = etab[first_extent * eesz:(first_extent + 1) * eesz]
            num_sectors, target_type = struct.unpack_from("<QI", x, 0)
            target_data = struct.unpack_from("<Q", x, 12)[0]
            target_source = struct.unpack_from("<I", x, 20)[0]
            if target_source != 0:
                raise SystemExit("vendor extent 使用其他 block device，不能按当前镜像偏移写入")
            if target_type != 0:
                raise SystemExit("vendor extent 不是线性映射")
            if num_sectors == 0 or target_data < first_sector or (target_data + num_sectors) * 512 > device_size:
                raise SystemExit("vendor extent 超出 block device 数据区域")
            print("super vendor: sectors", num_sectors, "target_data", target_data)
            return super_off + target_data * 512, num_sectors * 512
    raise SystemExit("super 里没有 vendor 分区")


def find_vendor_fs_region(img):
    """返回真正被挂载的 vendor ext4 文件系统在镜像里的字节偏移。"""
    parts = parse_gpt(img)
    if "super" in parts:
        print("GPT: 使用 super 分区，偏移", parts["super"][0])
        return find_super_vendor_region(img, *parts["super"])
    if "vendor" in parts:
        print("GPT: 直接使用 vendor 分区，偏移", parts["vendor"][0])
        return parts["vendor"]
    print("没有 GPT，按裸 ext4 处理")
    return 0, os.path.getsize(img)


def find_vendor_fs_offset(img):
    return find_vendor_fs_region(img)[0]


def find_super_vendor_offset(img, super_off):
    return find_super_vendor_region(img, super_off)[0]


class Ext4:
    def __init__(self, img, part_off, part_size=None):
        self.img = img
        self.part = part_off
        self.f = open(img, "rb")
        self.image_size = os.fstat(self.f.fileno()).st_size
        self.part_end = self.image_size if part_size is None else part_off + part_size
        if self.part < 0 or self.part_end > self.image_size or self.part_end <= self.part:
            self.f.close()
            raise SystemExit("ext4 分区边界不合法")
        sb = self.read_at(self.part + 1024, 1024)
        if len(sb) != 1024:
            raise SystemExit("ext4 超级块不完整")
        if struct.unpack_from("<H", sb, 56)[0] != 0xEF53:
            raise SystemExit("不是 ext4 超级块")
        log_bs = struct.unpack_from("<I", sb, 24)[0]
        if log_bs != 2:
            raise SystemExit("脚本只支持 4 KiB ext4 数据块")
        self.bs = 4096
        self.inodes_per_group = struct.unpack_from("<I", sb, 40)[0]
        self.inode_size = struct.unpack_from("<H", sb, 88)[0]
        self.incompat = struct.unpack_from("<I", sb, 96)[0]
        if not self.incompat & 0x40:
            raise SystemExit("不支持没有 extents 的 ext4")
        # 4 KiB 块时 GDT 在块 1；1 KiB 块时在块 2
        gdt_block = 2 if self.bs == 1024 else 1
        gd = self.read_at(self.part + gdt_block * self.bs, 64)
        self.inode_table = struct.unpack_from("<I", gd, 8)[0]
        self.desc_size = 32
        if self.incompat & 0x80:  # 64BIT
            self.desc_size = struct.unpack_from("<H", sb, 254)[0] or 64
            hi = struct.unpack_from("<I", gd, 40)[0]
            self.inode_table |= hi << 32

    def read_inode(self, ino):
        if not 1 <= ino <= self.inodes_per_group:
            raise SystemExit("inode 不在 group 0，当前解析器不支持，停止处理")
        off = self.part + self.inode_table * self.bs + (ino - 1) * self.inode_size
        return self.read_at(off, self.inode_size)

    def read_at(self, offset, size):
        if offset < self.part or size < 0 or offset + size > self.part_end:
            raise SystemExit("文件系统数据超出分区边界，停止处理")
        self.f.seek(offset)
        data = self.f.read(size)
        if len(data) != size:
            raise SystemExit("镜像读取不完整，停止处理")
        return data

    @staticmethod
    def get_size(node):
        lo = struct.unpack_from("<I", node, 4)[0]
        hi = struct.unpack_from("<I", node, 108)[0]
        return lo | (hi << 32)

    def _extent_node(self, ib):
        magic, entries, _max, depth = struct.unpack_from("<HHHH", ib, 0)
        if magic != 0xF30A:
            raise SystemExit("不是 extent 树")
        out = []
        if depth != 0:
            raise SystemExit("不支持多层 extent 树，停止处理")
        if entries > (len(ib) - 12) // 12:
            raise SystemExit("extent 表不完整")
        expected_logical = 0
        for i in range(entries):
            o = 12 + i * 12
            logical, ln, sh, sl = struct.unpack_from("<IHHI", ib, o)
            phys = (sh << 32) | sl
            if ln == 0 or ln > 32768 or logical != expected_logical:
                raise SystemExit("不支持空洞、未初始化或乱序 extent，停止处理")
            expected_logical += ln
            out.append((phys, ln))
        return out

    def extents(self, node):
        if len(node) < 112 or not struct.unpack_from("<I", node, 32)[0] & 0x80000:
            raise SystemExit("inode 未使用受支持的 extent 布局")
        return self._extent_node(node[40:100])

    def read_file(self, node):
        size = self.get_size(node)
        if size > 64 * 1024 * 1024:
            raise SystemExit("目录或键位文件异常过大，停止处理")
        data = bytearray()
        for phys, ln in self.extents(node):
            data += self.read_at(self.part + phys * self.bs, min(ln * self.bs, size - len(data)))
            if len(data) >= size:
                break
        if len(data) != size:
            raise SystemExit("extent 数据不足 inode 声明的文件大小")
        return bytes(data)

    def list_dir(self, node):
        data = self.read_file(node)
        ents = {}
        for boff in range(0, len(data), self.bs):
            blk = data[boff:boff + self.bs]
            pos = 0
            while pos + 8 <= len(blk):
                ino, rec_len, name_len, _ft = struct.unpack_from("<IHBB", blk, pos)
                if rec_len < 8 or rec_len % 4 or pos + rec_len > len(blk) or name_len > rec_len - 8:
                    raise SystemExit("目录记录损坏，停止处理")
                if ino:
                    ents[blk[pos + 8:pos + 8 + name_len].decode("utf-8", "replace")] = ino
                pos += rec_len
        return ents

    def lookup(self, path):
        ino = 2
        node = self.read_inode(ino)
        for part in path.strip("/").split("/"):
            if part == "":
                continue
            ents = self.list_dir(node)
            if part not in ents:
                raise SystemExit("路径不存在: %s" % part)
            ino = ents[part]
            node = self.read_inode(ino)
        return ino, node

    def blocks_of(self, node):
        """返回 [(物理块号, 逻辑块号)]，按逻辑顺序。"""
        out = []
        for i, (phys, ln) in enumerate(self.extents(node)):
            for j in range(ln):
                out.append((phys + j, i * 100000 + j))
        return out


def build_patched(orig):
    missing = []
    for code, name in ((29, b"CTRL_LEFT"), (125, b"META_LEFT")):
        mappings = re.findall(rb"^\s*key\s+" + str(code).encode() + rb"\s+(\w+)(?:[^\n]*)$", orig, re.M)
        if len(mappings) > 1 or (mappings and mappings[0] != name):
            raise SystemExit("key %d 已有冲突或重复映射，请先人工检查" % code)
        if not mappings:
            missing.append(b"key " + str(code).encode() + b"    " + name + b"\n")
    if not missing:
        raise SystemExit("qwerty.kl 已包含 CTRL_LEFT/META_LEFT（已打过补丁），不重复写入")
    if INSERT_AFTER not in orig:
        raise SystemExit("找不到插入锚点 SHIFT_RIGHT；镜像版本可能不同")
    if COMMENT_LINE not in orig:
        raise SystemExit(
            "找不到要缩短的注释行；文件可能已被改过，请先人工检查内容"
        )
    new = orig.replace(INSERT_AFTER, INSERT_AFTER + b"".join(missing), 1)
    delta = len(new) - len(orig)
    need = len(COMMENT_LINE) - delta
    if need < len(NEW_COMMENT) + 1:
        raise SystemExit("注释行太短，无法无损保持文件大小")
    repl = NEW_COMMENT + b" " * (need - len(NEW_COMMENT) - 1) + b"\n"
    assert len(repl) == need
    new = new.replace(COMMENT_LINE, repl, 1)
    if len(new) != len(orig):
        raise SystemExit("补丁后大小不一致")
    return new


def sha(b):
    return hashlib.sha256(b).hexdigest()


def create_backup(image):
    # Exclusive creation avoids overwriting a previous backup within one second.
    fd, backup = tempfile.mkstemp(prefix=os.path.basename(image) + ".bak.",
                                  dir=os.path.dirname(os.path.abspath(image)))
    os.close(fd)
    try:
        shutil.copy2(image, backup)
    except BaseException:
        os.unlink(backup)
        raise
    return backup


def restore_image(backup, image):
    # Stage in the same directory so a failed copy cannot truncate the live image.
    if os.path.exists(image) and os.path.samefile(backup, image):
        raise SystemExit("备份与目标是同一个文件")
    fd, staged = tempfile.mkstemp(prefix=".restore-", dir=os.path.dirname(os.path.abspath(image)))
    os.close(fd)
    try:
        shutil.copy2(backup, staged)
        with open(staged, "rb") as f:
            os.fsync(f.fileno())
        os.replace(staged, image)
    finally:
        if os.path.exists(staged):
            os.unlink(staged)


def write_patch(image, data_off, block_size, original, patched, verify):
    if len(original) != len(patched) or not 0 < len(patched) <= block_size:
        raise SystemExit("补丁大小不合法，停止写入")
    with open(image, "r+b") as f:
        if data_off < 0 or data_off + block_size > os.fstat(f.fileno()).st_size:
            raise SystemExit("目标数据块超出镜像范围，停止写入")
        f.seek(data_off)
        old_block = f.read(block_size)
        if len(old_block) != block_size or old_block[:len(original)] != original:
            raise SystemExit("镜像在分析后已变化或读取不完整，停止写入")
        try:
            f.seek(data_off)
            if f.write(patched) != len(patched):
                raise OSError("补丁写入不完整")
            f.flush()
            os.fsync(f.fileno())
            f.seek(data_off)
            if f.read(block_size) != patched + old_block[len(patched):]:
                raise OSError("数据块读回不一致")
            verify()
        except BaseException:
            f.seek(data_off)
            if f.write(old_block) != len(old_block):
                raise OSError("回滚写入不完整，请从备份恢复")
            f.flush()
            os.fsync(f.fileno())
            f.seek(data_off)
            if f.read(block_size) != old_block:
                raise OSError("回滚校验失败，请从备份恢复")
            print("补丁校验失败：已还原目标数据块；完整恢复请使用备份", file=sys.stderr)
            raise


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("image", nargs="?", default=DEFAULT_IMG)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    g.add_argument("--restore", metavar="BACKUP")
    ap.add_argument("--backup", action="store_true", help="写入前把整个镜像另存一份")
    args = ap.parse_args()

    if args.restore:
        if not os.path.exists(args.restore):
            raise SystemExit("备份不存在: %s" % args.restore)
        restore_image(args.restore, args.image)
        print("已恢复:", args.image)
        return

    part, part_size = find_vendor_fs_region(args.image)
    fs = Ext4(args.image, part, part_size)
    ino, node = fs.lookup(TARGET.decode())
    if not stat.S_ISREG(struct.unpack_from("<H", node)[0]):
        raise SystemExit("目标不是普通文件，停止处理")
    orig = fs.read_file(node)
    patched = build_patched(orig)
    blocks = fs.blocks_of(node)
    if len(blocks) != 1:
        raise SystemExit("文件跨越 %d 个块，脚本只处理单块文件" % len(blocks))
    phys_block = blocks[0][0]
    data_off = part + phys_block * fs.bs
    fs.read_at(data_off, fs.bs)  # dry-run also checks the complete target block.

    print("镜像      :", args.image)
    print("分区偏移  :", part)
    print("inode     :", ino)
    print("文件大小  :", len(orig), "->", len(patched))
    print("数据块    :", phys_block, "偏移", data_off)
    print("原 sha256 :", sha(orig))
    print("新 sha256 :", sha(patched))
    print("原 CTRL_LEFT:", b"CTRL_LEFT" in orig, " 新 CTRL_LEFT:", b"CTRL_LEFT" in patched)

    if args.dry_run:
        fs.f.close()
        print("dry-run：没有写入")
        return

    if args.backup:
        backup = create_backup(args.image)
        print("备份      :", backup)
    else:
        print("提示      : 没有 --backup，请确认已有镜像备份")

    fs.f.close()
    def verify():
        fs2 = Ext4(args.image, part, part_size)
        try:
            _, node2 = fs2.lookup(TARGET.decode())
            if fs2.read_file(node2) != patched:
                raise SystemExit("写后 ext4 读回不一致")
        finally:
            fs2.f.close()
    write_patch(args.image, data_off, fs.bs, orig, patched, verify)

    print("写后校验  : ext4 读回一致，目标数据块内其余字节未变（未全盘比对）")
    print("完成。冷启动模拟器后验证：dumpsys input | grep -A10 qwerty2")


if __name__ == "__main__":
    main()
