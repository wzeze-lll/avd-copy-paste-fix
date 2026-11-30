"""Temporary synthetic ext4 image only: never opens the SDK or an AVD."""
import contextlib
import io
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import patch_vendor_keylayout as tool


def image_fixture():
    bs = 4096
    data = bytearray(bs * 8)
    sb = 1024
    struct.pack_into('<I', data, sb+24, 2)
    struct.pack_into('<I', data, sb+40, 32)
    struct.pack_into('<H', data, sb+56, 0xef53)
    struct.pack_into('<H', data, sb+88, 128)
    struct.pack_into('<I', data, sb+96, 0x40)
    struct.pack_into('<I', data, bs+8, 2)
    original = tool.COMMENT_LINE + tool.INSERT_AFTER + b'# fixture\n'
    for ino, block, name, child in [(2,4,b'usr',3),(3,5,b'keylayout',4),(4,6,b'qwerty.kl',5),(5,7,b'',0)]:
        off=bs*2+(ino-1)*128
        struct.pack_into('<H',data,off,0o40755 if child else 0o100644)
        struct.pack_into('<I',data,off+4,bs if child else len(original))
        struct.pack_into('<I',data,off+32,0x80000)
        struct.pack_into('<HHHHI',data,off+40,0xf30a,1,4,0,0)
        struct.pack_into('<IHHI',data,off+52,0,1,0,block)
        if child:
            struct.pack_into('<IHBB',data,bs*block,child,bs,len(name),2 if child<5 else 1)
            data[bs*block+8:bs*block+8+len(name)] = name
        else: data[bs*block:bs*block+len(original)]=original
    return bytes(data), original

class ImageFlowTests(unittest.TestCase):
    def test_cli_dry_run_apply_and_restore(self):
        original, text = image_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            image=Path(tmp)/'system.img';image.write_bytes(original)
            def run(*args):
                return subprocess.run([sys.executable,tool.__file__,str(image),*args],capture_output=True,text=True)
            result=run('--dry-run');self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(image.read_bytes(),original)
            result=run('--apply','--backup');self.assertEqual(result.returncode,0,result.stderr)
            expected=bytearray(original);expected[7*4096:7*4096+len(text)]=tool.build_patched(text)
            self.assertEqual(image.read_bytes(),expected)
            backups=list(Path(tmp).glob('system.img.bak.*'));self.assertEqual(len(backups),1)
            self.assertEqual(backups[0].read_bytes(),original)
            self.assertNotEqual(run('--apply').returncode,0) # repeat refused
            result=run('--restore',str(backups[0]));self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(image.read_bytes(),original)

    def test_failed_verification_rolls_back_whole_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            image=Path(tmp)/'image';original=b'prefix'+b'A'*4096+b'suffix';image.write_bytes(original)
            def fail(): raise ValueError('fixture verification failed')
            with contextlib.redirect_stderr(io.StringIO()),self.assertRaises(ValueError):
                tool.write_patch(image,6,4096,b'AA',b'BB',fail)
            self.assertEqual(image.read_bytes(),original)

    def test_changed_or_truncated_image_is_never_written(self):
        for data in (b'A'*4095,b'C'*4096):
            with tempfile.TemporaryDirectory() as tmp:
                image=Path(tmp)/'image';image.write_bytes(data)
                with self.assertRaises(SystemExit):tool.write_patch(image,0,4096,b'AA',b'BB',lambda:None)
                self.assertEqual(image.read_bytes(),data)

    def test_backups_do_not_overwrite_and_failed_restore_preserves_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            image=Path(tmp)/'image';image.write_bytes(b'original')
            first=tool.create_backup(str(image));second=tool.create_backup(str(image))
            self.assertNotEqual(first,second)
            image.write_bytes(b'current')
            def broken_copy(src,dst):Path(dst).write_bytes(b'partial');raise OSError('disk full')
            with patch.object(tool.shutil,'copy2',side_effect=broken_copy),self.assertRaises(OSError):
                tool.restore_image(first,str(image))
            self.assertEqual(image.read_bytes(),b'current')
            self.assertEqual(Path(first).read_bytes(),b'original')
            self.assertEqual(list(Path(tmp).glob('.restore-*')),[])

    def test_truncated_file_data_is_rejected(self):
        data,_=image_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            image=Path(tmp)/'image';image.write_bytes(data[:7*4096+20])
            fs=tool.Ext4(image,0)
            try:
                _,node=fs.lookup('/usr/keylayout/qwerty.kl')
                with self.assertRaises(SystemExit):fs.read_file(node)
            finally:fs.f.close()

if __name__=='__main__':unittest.main()
