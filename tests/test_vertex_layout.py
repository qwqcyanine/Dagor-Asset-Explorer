"""Run with: python -m unittest discover -s tests"""
import sys
import unittest
from pathlib import Path
from struct import pack
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "dae"))
from parse.mesh import MatVData
from util.fileread import BinFile


class SkinnedVertexLayoutTest(unittest.TestCase):
    def test_format15_mixed_channel_orders(self):
        # bones/weights first (default layout), then a pos-first vertex as used by War Thunder's ammo belts
        boneFirst = bytes((1, 1, 1, 1, 0, 0, 255, 0)) + pack("<4h", 100, 200, 300, 32767) + bytes(4) + pack("<2h", 4096, -4096)
        posFirst = pack("<4h", -400, 500, -600, 32767) + bytes(4) + pack("<2h", 2048, 2048) + bytes((2, 2, 2, 2, 0, 0, 255, 0))

        vd = object.__new__(MatVData.VertexData)
        vd._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 15, getVertexStride=lambda: 24, getVertexCnt=lambda: 2)
        vd.__processVertices__(BinFile(boneFirst + posFirst))

        self.assertEqual(vd.getVertices(), [[100 / 32768, 200 / 32768, 300 / 32768], [-400 / 32768, 500 / 32768, -600 / 32768]])
        self.assertEqual(vd.getUVs(), [(1.0, 2.0), (0.5, 0.5)])
        self.assertEqual(vd.getSkin(), [((1, 1.0),), ((2, 1.0),)])

    def test_skin_weights_blend(self):
        vert = bytes((7, 7, 16, 7, 0, 25, 230, 0)) + pack("<4h", 1, 2, 3, 32767) + bytes(4) + pack("<2h", 0, 0)
        vd = object.__new__(MatVData.VertexData)
        vd._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 15, getVertexStride=lambda: 24, getVertexCnt=lambda: 1)
        vd.__processVertices__(BinFile(vert))

        self.assertEqual(vd.getSkin(), [((7, 25 / 255), (16, 230 / 255))])

    def test_format26_28_and_format25_24_skinned(self):
        v26 = bytes(4) + pack("<4h", 3276, -6553, 9830, 32767) + bytes(4) + pack("<2h", 2048, -2048) + bytes((3, 4, 0, 0, 200, 55, 0, 0))
        vd26 = object.__new__(MatVData.VertexData)
        vd26._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 26, getVertexStride=lambda: 28, getVertexCnt=lambda: 1)
        vd26.__processVertices__(BinFile(v26))
        self.assertTrue(vd26.isShortPos)
        self.assertEqual(vd26.getVertices(), [[3276 / 32768, -6553 / 32768, 9830 / 32768]])
        self.assertEqual(vd26.getUVs(), [(0.5, 1.5)])
        self.assertEqual(vd26.getSkin(), [((3, 200 / 255), (4, 55 / 255))])

        v25 = pack("<4h", 1024, 2048, -1024, 32767) + bytes(4) + pack("<2h", 4096, 4096) + bytes((5, 0, 0, 0, 255, 0, 0, 0))
        vd25 = object.__new__(MatVData.VertexData)
        vd25._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 25, getVertexStride=lambda: 24, getVertexCnt=lambda: 1)
        vd25.__processVertices__(BinFile(v25))
        self.assertTrue(vd25.isShortPos)
        self.assertEqual(vd25.getSkin(), [((5, 1.0),)])

    def test_format16_28_mixed_channel_orders(self):
        boneFirst = bytes(4) + bytes((2, 0, 0, 0, 255, 0, 0, 0)) + pack("<4h", 100, 200, 300, 32767) + bytes(4) + pack("<2h", 4096, 0)
        posFirst = bytes(4) + pack("<4h", -100, -200, -300, 32767) + bytes(4) + pack("<2h", 2048, 2048) + bytes((9, 0, 0, 0, 255, 0, 0, 0))

        vd = object.__new__(MatVData.VertexData)
        vd._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 16, getVertexStride=lambda: 28, getVertexCnt=lambda: 2)
        vd.__processVertices__(BinFile(boneFirst + posFirst))

        self.assertEqual(vd.getVertices(), [[100 / 32768, 200 / 32768, 300 / 32768], [-100 / 32768, -200 / 32768, -300 / 32768]])
        self.assertEqual(vd.getUVs(), [(1.0, 1.0), (0.5, 0.5)])
        self.assertEqual(vd.getSkin(), [((2, 1.0),), ((9, 1.0),)])

    def test_format15_32_and_format4_24_float_positions(self):
        v15 = pack("<3f4x2f", 1.5, 2.5, -0.5, 0.25, 0.75) + bytes((4, 0, 0, 0, 255, 0, 0, 0))
        vd15 = object.__new__(MatVData.VertexData)
        vd15._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 15, getVertexStride=lambda: 32, getVertexCnt=lambda: 1)
        vd15.__processVertices__(BinFile(v15))
        self.assertFalse(vd15.isShortPos)
        self.assertEqual(vd15.getVertices(), [[1.5, 2.5, -0.5]])
        self.assertEqual(vd15.getUVs(), [(0.25, -0.75)])
        self.assertEqual(vd15.getSkin(), [((4, 1.0),)])

        v4 = pack("<3f4x2h4x", -1.0, 0.5, 2.0, 4096, 2048)
        vd4 = object.__new__(MatVData.VertexData)
        vd4._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 4, getVertexStride=lambda: 24, getVertexCnt=lambda: 1)
        vd4.__processVertices__(BinFile(v4))
        self.assertFalse(vd4.isShortPos)
        self.assertEqual(vd4.getVertices(), [[-1.0, 0.5, 2.0]])
        self.assertEqual(vd4.getUVs(), [(1.0, 0.5)])

    def test_empty_and_no_uv_and_uv_first_formats(self):
        # Empty buffer
        vd0 = object.__new__(MatVData.VertexData)
        vd0._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 15, getVertexStride=lambda: 24, getVertexCnt=lambda: 0)
        vd0.__processVertices__(BinFile(b""))
        self.assertEqual(vd0.getVertices(), [])
        self.assertEqual(vd0.getUVs(), [])
        self.assertEqual(vd0.getSkin(), [])

        # Format 1-12: FLOAT_VERTEX + NO_UV
        vd1 = object.__new__(MatVData.VertexData)
        vd1._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 1, getVertexStride=lambda: 12, getVertexCnt=lambda: 1)
        vd1.__processVertices__(BinFile(pack("<3f", 1.25, -2.5, 3.0)))
        self.assertEqual(vd1.getVertices(), [[1.25, -2.5, 3.0]])
        self.assertEqual(vd1.getUVs(), [(0, 0)])
        self.assertIsNone(vd1.getSkin())

        # Format 5-24: SHORT_UV before SHORT_VERTEX (ship) vs pos@+8/uv@+20 (tank camo net LOD / aircraft prop)
        vd5 = object.__new__(MatVData.VertexData)
        vd5._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 5, getVertexStride=lambda: 24, getVertexCnt=lambda: 3)
        ship5 = pack("<2h4h12x", 2048, -2048, 16384, -16384, 0, 32767)
        ship5Norm7fff = pack("<2h4h2xh8x", 1024, 1024, 8192, 0, -8192, 32767, 32767)
        camo5 = bytes((0, 0, 0, 255)) + pack("<2h4h4x2h", 100, 200, -16384, 8192, 4096, 32767, 4096, -4096)
        vd5.__processVertices__(BinFile(ship5 + ship5Norm7fff + camo5))
        self.assertEqual(vd5.getVertices(), [[0.5, -0.5, 0.0], [0.25, 0.0, -0.25], [-0.5, 0.25, 0.125]])
        self.assertEqual(vd5.getUVs(), [(0.5, 1.5), (0.25, 0.75), (1.0, 2.0)])

    def test_format17_32_camo_net_and_ship_skinned(self):
        # Tank camo net (dynamic_tank_net_atest): vcol(4), uv1(4), skin(8), pos(8, w=0x7fff@+22), norm(4), uv0(4)
        camoNet = (
            bytes((255, 255, 255, 0))
            + pack("<2h", 1000, 500)
            + bytes((9, 27, 0, 0, 43, 212, 0, 0))
            + pack("<4h", 16384, -8192, 4096, 32767)
            + bytes(4)
            + pack("<2h", 2048, -2048)
        )
        # Ship skinned (dynamic_masked_ship): uv(4), skin(8), pos(8, w=0x7fff@+18), norm(4), uv0(4), uv1(4)
        shipSkinned = (
            pack("<2h", 8000, 9000)
            + bytes((3, 0, 0, 0, 255, 0, 0, 0))
            + pack("<4h", -4096, 8192, -16384, 32767)
            + bytes(4)
            + pack("<2h2h", 1024, 3072, 0, 0)
        )

        vd = object.__new__(MatVData.VertexData)
        vd._VertexData__gvData = SimpleNamespace(getStorageFormat=lambda: 17, getVertexStride=lambda: 32, getVertexCnt=lambda: 2)
        vd.__processVertices__(BinFile(camoNet + shipSkinned))

        self.assertTrue(vd.isShortPos)
        self.assertEqual(vd.getVertices(), [[0.5, -0.25, 0.125], [-0.125, 0.25, -0.5]])
        self.assertEqual(vd.getUVs(), [(0.5, 1.5), (0.25, 0.25)])
        self.assertEqual(vd.getSkin(), [((9, 43 / 255), (27, 212 / 255)), ((3, 1.0),)])


if __name__ == "__main__":
    unittest.main()
