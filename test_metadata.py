"""Bounded metadata parsing with synthetic GPT/LP records, never SDK images."""
import contextlib
import hashlib
import io
from pathlib import Path
import struct
import tempfile
import unittest
import patch_vendor_keylayout as tool
from test_image_flow import image_fixture


def lp_fixture(change=None):
    data=bytearray(128*1024);pos=4096
    header=bytearray(128);tables=bytearray(52+24+64)
    struct.pack_into('<IHHI',header,0,0x414c5030,10,0,128)
    struct.pack_into('<I',header,44,len(tables))
    struct.pack_into('<III',header,80,0,1,52)
    struct.pack_into('<III',header,92,52,1,24)
    struct.pack_into('<III',header,116,76,1,64)
    tables[:6]=b'vendor';struct.pack_into('<IIII',tables,36,1,0,1,0)
    struct.pack_into('<QIQI',tables,52,64,0,64,0)
    struct.pack_into('<Q',tables,76,64);struct.pack_into('<Q',tables,92,len(data))
    tables[100:105]=b'super'
    if change:change(header,tables)
    header[48:80]=hashlib.sha256(tables).digest()
    header[12:44]=hashlib.sha256(header).digest()
    data[pos:pos+128]=header;data[pos+128:pos+128+len(tables)]=tables
    return data

class MetadataTests(unittest.TestCase):
    def lp(self,data):
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/'image';file.write_bytes(data)
            with contextlib.redirect_stdout(io.StringIO()):return tool.find_super_vendor_region(file,0,len(data))

    def test_valid_lp_and_checksums(self):
        self.assertEqual(self.lp(lp_fixture()),(32768,32768))
        for offset in (4096+12,4096+128):
            data=lp_fixture();data[offset]^=1
            with self.assertRaisesRegex(SystemExit,'校验和'):self.lp(data)

    def test_table_index_size_and_extent_bounds(self):
        for mutate in (
            lambda h,t:struct.pack_into('<I',t,40,9),
            lambda h,t:struct.pack_into('<I',h,88,1),
            lambda h,t:struct.pack_into('<I',h,44,0xffffffff),
            lambda h,t:struct.pack_into('<Q',t,64,0xffff),
            lambda h,t:struct.pack_into('<Q',t,64,1),
            lambda h,t:struct.pack_into('<I',t,72,1),
        ):
            with self.subTest(mutate=mutate),self.assertRaises(SystemExit):self.lp(lp_fixture(mutate))

    def test_gpt_rejects_bad_table_and_partition_bounds(self):
        base=bytearray(4096);base[512:520]=b'EFI PART'
        struct.pack_into('<QII',base,512+72,2,1,128)
        base[1024:1040]=b'G'*16;struct.pack_into('<QQ',base,1056,4,7)
        base[1080:1092]='vendor'.encode('utf-16le')
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/'image';file.write_bytes(base)
            self.assertEqual(tool.parse_gpt(file)['vendor'],(2048,2048))
            for offset,fmt,value in [(512+84,'I',0),(512+80,'I',0xffffffff),(1064,'Q',99)]:
                data=bytearray(base);struct.pack_into('<'+fmt,data,offset,value);file.write_bytes(data)
                with self.assertRaises(SystemExit):tool.parse_gpt(file)

    def test_ext4_cannot_read_a_neighboring_partition(self):
        data,_=image_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            file=Path(tmp)/'image';file.write_bytes(data+b'neighbor'*1024)
            fs=tool.Ext4(file,0,7*4096)
            try:
                _,node=fs.lookup('/usr/keylayout/qwerty.kl')
                with self.assertRaisesRegex(SystemExit,'分区边界'):fs.read_file(node)
            finally:fs.f.close()

if __name__=='__main__':unittest.main()
