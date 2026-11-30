import io
import struct
import unittest
from patch_vendor_keylayout import Ext4, build_patched, COMMENT_LINE, INSERT_AFTER

class PatchTests(unittest.TestCase):
    def sample(self, extra=b''):
        return COMMENT_LINE + INSERT_AFTER + extra + b'# padding\n'

    def test_preserves_size_and_is_idempotent(self):
        original=self.sample(); patched=build_patched(original)
        self.assertEqual(len(original),len(patched))
        self.assertIn(b'CTRL_LEFT',patched);self.assertIn(b'META_LEFT',patched)
        with self.assertRaises(SystemExit):build_patched(patched)

    def test_existing_ctrl_is_not_duplicated(self):
        original=self.sample(b'key 29 CTRL_LEFT\n')
        patched=build_patched(original)
        self.assertEqual(patched.count(b'CTRL_LEFT'),1)
        self.assertEqual(len(original),len(patched))

    def test_comments_do_not_count_as_mappings(self):
        patched=build_patched(self.sample(b'# CTRL_LEFT META_LEFT\n'))
        self.assertIn(b'key 29',patched);self.assertIn(b'key 125',patched)

    def test_conflicting_and_duplicate_mappings_fail(self):
        for extra in (b'key 29 ALT_LEFT\n',b'key 29 CTRL_LEFT\nkey 29 CTRL_LEFT\n'):
            with self.assertRaises(SystemExit):build_patched(self.sample(extra))

    def test_non_group_zero_inode_rejected_before_io(self):
        fs=Ext4.__new__(Ext4);fs.inodes_per_group=128
        for ino in (0,129):
            with self.assertRaises(SystemExit):fs.read_inode(ino)

    def test_unsupported_extents_rejected(self):
        fs=Ext4.__new__(Ext4)
        for logical,length,depth in ((1,1,0),(0,32769,0),(0,1,1),(0,0,0)):
            data=struct.pack('<HHHHI',0xf30a,1,4,depth,0)+struct.pack('<IHHI',logical,length,0,42)
            with self.assertRaises(SystemExit):fs._extent_node(data)
        data=struct.pack('<HHHHI',0xf30a,1,4,0,0)+struct.pack('<IHHI',0,1,0,42)
        self.assertEqual(fs._extent_node(data),[(42,1)])

if __name__=='__main__':unittest.main()
