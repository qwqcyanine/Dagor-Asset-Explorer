import sys
import tempfile
import unittest
from pathlib import Path
from struct import pack
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "dae"))

from parse.datablock import DataBlock, SharedDataBlock
from parse.material import DDSx
from parse.mesh import MatVData
from parse.realres import DynModel, Model, RendInst
from util.assetcacher import AssetCacher
from util.decompression import CompressedData
from util.fileread import BinFile, decodeText
from util.glide import cacheHQTextures


class PkgInfantryFixesTest(unittest.TestCase):
    def test_compressed_data_uncompressed_passthrough(self):
        payload = b"raw-collision-stream"
        # 24-bit size with cMethod=0x00 in top byte
        raw = pack("<I", len(payload)) + payload
        cd = CompressedData(BinFile(raw))
        self.assertEqual(cd.cMethod, 0x00)
        self.assertEqual(cd.decompress(), payload)

    def test_decode_text_utf8_and_cp1251_fallback(self):
        self.assertEqual(decodeText("alpha_测试".encode("utf-8")), "alpha_测试")
        self.assertEqual(decodeText("башня_с".encode("cp1251")), "башня_с")

    def test_datablock_get_by_name_cache_and_string_param(self):
        shared = SharedDataBlock(0, 0, 2, 0, 0)
        shared.sharedNameMap = ("first", "second", "str_param")
        shared.params = BinFile(pack("<2I", 0x01000003, 0))
        shared.paramsData = "кириллица".encode("cp1251") + b"\x00extra"

        child1 = DataBlock(1, 1, 0, 0, 0, shared)
        shared.addDataBlock(child1)
        self.assertIs(shared.getByName("first"), child1)
        with self.assertRaises(IndexError):
            shared.getByName("second")

        # Adding a child invalidates the cached lookup map
        child2 = DataBlock(2, 0, 0, 0, 0, shared)
        shared.addDataBlock(child2)
        self.assertIs(shared.getByName("second"), child2)
        self.assertEqual(child1.getParamById(0)[1], "кириллица")

    def test_rendinst_read_textures_empty_and_padding(self):
        # texMapSz=0x10 followed by 16 zero bytes (texIndicesOfs=0, texCnt=0, pad=8) and sentinel
        buf = BinFile(pack("<I", 0x10) + bytes(0x10) + b"TAIL")
        ri = RendInst("dummy.grp", name="empty_tex", size=buf.getSize())
        ri._readTextures(buf)
        self.assertEqual(ri.textures, [])
        self.assertEqual(buf.read(4), b"TAIL")

    def test_rendinst_uncompressed_inline_mvd_and_empty_vdata_get_model(self):
        # Minimal inline uncompressed MatVData: 1 GVD with 1 vertex (format 1, stride 12), 0 indices
        # Header (0x20): matOfs=0, matCnt=0, pad(8), gvdOfs=0x20, gvdCnt=1, pad(8)
        gvd = pack("<IB", 1, 12) + b"\x00\x00\x00" + pack("<IHHII", 0, 0, 0, 0, 1) + bytes(8)
        vdata = pack("<3f", 1.0, 2.0, 3.0)
        mvd_bytes = pack("<II8xII8x", 0, 0, 0x20, 1) + gvd + vdata
        buf = BinFile(mvd_bytes + b"NEXT")

        ri = RendInst("dummy.grp", name="uncompressed_mvd", size=buf.getSize())
        ri._setTextureCount(0)
        ri._setMaterialCount(0)
        ri._setTextures([])
        ri.vdataNum = 1
        ri.mvdHdrSz = 0x20
        ri.mvdHdrFlag = False
        ri._readMatVData(buf)
        self.assertIsNotNone(ri.mvd)
        self.assertEqual(buf.read(4), b"NEXT")

        # Empty RendInst (vdataNum == 0 -> mvd is None) must still build an empty Model cleanly
        empty_ri = RendInst("dummy.grp", name="empty_ri", size=1)
        empty_ri._setDataComputed()
        empty_ri._setMatVData(None)
        empty_ri._setMaterials(None)
        empty_ri._setTextures([])
        empty_ri._RendInst__occ = ((0, 10.0),)
        mdl = empty_ri.getModel(0)
        self.assertEqual(mdl.getFaceCount(), 0)

    def test_rendinst_read_model_data_extended_0x88_header(self):
        # blkSz=0x88, lodCnt=1, flag 0x00010000 at +0x38 (lower 16 bits == 0 -> no impostor seek)
        data_body = pack("<I8x6f3fff", 1, 0, 0, 0, 1, 1, 1, 0, 0, 0, 1.0, 1.0)
        data_body += pack("<I", 0x00010000) + bytes(0x88 - 4 - len(data_body) - 4)
        occ = pack("<QfI", 8, 50.0, 0)
        buf = BinFile(pack("<I", 0x88) + data_body + occ + b"MESH")

        ri = RendInst("dummy.grp", name="bucket_lid", size=buf.getSize())
        ri._readModelData(buf)
        self.assertEqual(ri.lodCount, 1)
        self.assertEqual(buf.read(4), b"MESH")

    def test_compute_mvd_scales_only_short_vertices(self):
        ri = RendInst("dummy.grp", name="scale_test", size=1)
        mdl = Model("scale_test", vertScale=(10.0, 10.0, 10.0), vertOffet=(1.0, 2.0, 3.0, 0.0))
        obj = mdl.newObject("body")

        float_vd = SimpleNamespace(
            isShortPos=False,
            getVertices=lambda: [(1.5, 2.5, 3.5), (4.0, 5.0, 6.0), (7.0, 8.0, 9.0)],
            getUVs=lambda: [(0.0, 0.0)] * 3,
            getFaces=lambda: [(0, 1, 2)],
        )
        short_vd = SimpleNamespace(
            isShortPos=True,
            getVertices=lambda: [(0.5, 0.0, -0.5), (0.0, 0.5, 0.0), (0.0, 0.0, 0.0)],
            getUVs=lambda: [(0.0, 0.0)] * 3,
            getFaces=lambda: [(0, 1, 2)],
        )
        mvd = SimpleNamespace(getVertexData=lambda idx: (float_vd, short_vd)[idx])
        elems = (
            SimpleNamespace(vdOrderIndex=0, vData=0, baseVertex=0, startI=0, numFace=1, mat=0),
            SimpleNamespace(vdOrderIndex=1, vData=1, baseVertex=0, startI=0, numFace=1, mat=0),
        )
        ri._computeMvdShaderMesh(mvd, elems, mdl, obj, [None, None], {})
        # Float vertices stay unscaled; short vertices apply vertScale + vertOffet
        self.assertEqual(mdl.getVertex(0), (1.5, 2.5, 3.5))
        self.assertEqual(mdl.getVertex(3), (6.0, 2.0, -2.0))

    def test_skinned_only_dynmodel_keeps_gameresdesc_textures(self):
        AssetCacher.clearCache()
        self.addCleanup(AssetCacher.clearCache)
        fake_desc = SimpleNamespace(
            filePath="dynModelDesc.bin",
            hasName=lambda name: name == "soldier_head_dynmodel",
            getModelTextures=lambda name: ("head_tex_d*", "head_tex_n*"),
            getModelMaterials=lambda name: [],
        )
        AssetCacher.appendGameResDesc(fake_desc)

        header = pack("<5I", 0x38, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0x20)
        dm = DynModel("dummy.grp", name="soldier_head_dynmodel", size=len(header))
        dm._readHeader(BinFile(header))
        self.assertEqual(dm.textures, ("head_tex_d*", "head_tex_n*"))
        self.assertIsNone(dm.materials)

    def test_ddsx_a16b16g16r16f_mip_size(self):
        ddsx = object.__new__(DDSx)
        self.assertEqual(ddsx.getMipSize(32, 64, b"q\x00\x00\x00"), 32 * 64 * 8)

    def test_cache_hq_textures_searches_pkg_infantry_hq(self):
        AssetCacher.clearCache()
        self.addCleanup(AssetCacher.clearCache)

        class FakeTex:
            def __init__(self, name, px):
                self.name = name
                self._px = px

            def getPixelCnt(self):
                return self._px

        with tempfile.TemporaryDirectory() as root:
            pack_path = Path(root) / "content.hq" / "pkg_infantry_hq" / "res" / "pkg_infantry_hq_equipment" / "ak_12.dxp.bin"
            pack_path.parent.mkdir(parents=True)
            pack_path.touch()

            fake_pack = SimpleNamespace(getPackedFiles=lambda: [FakeTex("ak_12_base_tex_d", 2048 * 2048)])
            with patch("parse.material.DDSxTexturePack2", return_value=fake_pack) as mock_pack:
                found = cacheHQTextures(root, ["ak_12_base_tex_d*"])

            self.assertEqual(found, 1)
            mock_pack.assert_called_once_with(str(pack_path))
            cached = AssetCacher.getCachedAsset(FakeTex, "ak_12_base_tex_d")
            self.assertEqual(len(cached), 1)
            self.assertEqual(cached[0].getPixelCnt(), 2048 * 2048)


if __name__ == "__main__":
    unittest.main()
