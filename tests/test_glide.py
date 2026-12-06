"""Run with: python -m unittest discover -s tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "dae"))
from parse.realres import Model, SMD, SourceModel, bindNode
from util.glide import GLIDE_KEEP_BONES, TRACK_R_SUFFIX, defaultOptions, gearbox, generateLua, glideCollisionNodes, resolveShellMesh, splitTrackMaterials, tankCannonStats, tankKeepBones, tankMassCenter, tankSuspension, turretLimits, wheelLoadFactors


def track(mdl:Model, name:str, mat:str, vPerMeter:float):
    # ground run (y=0) and top run (y=1) quads along x, u across the width
    obj = mdl.newObject(name)
    base = mdl.vertCnt
    verts, uvs = [], []
    for y in (0.0, 1.0):
        for x in (0.0, 1.0):
            for z, u in ((0.0, 0.0), (0.2, 1.0)):
                verts.append((x, y, z))
                uvs.append((u, x * vPerMeter * (1 if y == 0 else -1)))
    mdl.appendVerts(verts, uvs, scale = False)
    obj.appendMaterial(mat)
    for q in (0, 4):
        a, b, c, d = (base + q + i for i in range(4))
        obj.appendFace((a, c, b))
        obj.appendFace((b, c, d))


class GlideTest(unittest.TestCase):
    def test_collision_prefers_cls_and_drops_gun(self):
        self.assertEqual(glideCollisionNodes(["cls_body", "cls_gun", "cls_turret", "body_dm", "gun_barrel_dm"]), {"cls_body", "cls_turret"})
        self.assertEqual(glideCollisionNodes(["hull", "gun_barrel"]), {"hull"})

    def test_right_track_gets_own_material_and_scroll_rate(self):
        mdl = Model("tank")
        track(mdl, "track_l", "track_mat", 2.0)
        track(mdl, "track_r", "track_mat", -2.0)
        tracks = splitTrackMaterials(mdl)

        self.assertEqual(tracks["l"][0], ["track_mat"])
        self.assertEqual(tracks["r"][0], ["track_mat" + TRACK_R_SUFFIX])
        # getVertex scales meters to Source units (x40)
        self.assertAlmostEqual(tracks["l"][1], 2.0 / 40)
        self.assertAlmostEqual(tracks["r"][1], -2.0 / 40)

    def test_default_options_from_blk(self):
        blk = {"mass": 50000.0, "maxFwdSpeed": 75.0, "maxRevSpeed": 10.0,
            "VehiclePhys": {"Mass": {"TakeOff": 46000.0}, "mechanics": {"steerType": "differential"}}}
        self.assertEqual(defaultOptions(blk), {
            "singleFlow": False, "mass": 46000.0, "maxFwdSpeed": 75.0, "maxRevSpeed": 10.0,
            "suspensionSag": 12.5, "suspensionDamping": 50.0, "upgraded": True, "wheeled": False,
        })
        self.assertTrue(defaultOptions(None)["singleFlow"])
        self.assertFalse(defaultOptions({"VehiclePhys": {"mechanics": {"steerType": "clutch_braking", "neutralGearRatio": 2.1}}})["singleFlow"])
        self.assertTrue(defaultOptions({"VehiclePhys": {"mechanics": {"steerType": "clutch_braking"}}})["singleFlow"])

        # Gearbox kinematics override WT's dummy 75/10 AI speed hints (e.g. M1A2 SEPv3)
        abrams = {
            "maxFwdSpeed": 75.0, "maxRevSpeed": 10.0,
            "VehiclePhys": {
                "engine": {"maxRPM": 3000.0},
                "mechanics": {
                    "driveGearRadius": 0.32, "mainGearRatio": 0.888, "sideGearRatio": 4.67,
                    "gearRatios": {"ratio": [-2.289, -8.305, 0.0, 5.887, 3.021, 1.891, 1.278]},
                },
            },
        }
        opts = defaultOptions(abrams)
        self.assertAlmostEqual(opts["maxFwdSpeed"], 68.3, places=1)
        self.assertAlmostEqual(opts["maxRevSpeed"], 38.1, places=1)

    def test_find_tank_blk_matches_suffixed_and_country_and_model_field(self):
        from unittest.mock import patch
        from util.glide import findTankBlk

        blks = {
            "gamedata/units/tankmodels/uk_m1a2_sep3_abrams.blk": {"model": "m1a2_sep3", "country": "uk"},
            "gamedata/units/tankmodels/us_m1a2_sep3_abrams.blk": {"model": "m1a2_sep3", "country": "us"},
            "gamedata/units/tankmodels/cn_m41_a3_walker_bulldog.blk": {"model": "m41a3", "country": "cn"},
        }
        class FakeVfs:
            files = list(blks)
            def readBlk(self, f): return dict(blks[f])

        with patch("util.glide.findGameRoot", return_value="wt"), patch("util.glide.VROMFS", return_value=FakeVfs()):
            self.assertEqual(findTankBlk("wt/content/base/res/tanks/usa_m1a2_sep3.grp", "m1a2_sep3")["country"], "us")
            self.assertEqual(findTankBlk("wt/content/base/res/tanks/uk_m1a2_sep3.grp", "m1a2_sep3")["country"], "uk")
            self.assertEqual(findTankBlk("wt/content/base/res/tanks/cn_m41_bulldog.grp", "m41a3")["country"], "cn")

    def test_wheels_lifted_by_suspension_travel(self):
        class Node:
            def __init__(self, name, x, y, z):
                self.name, self.children, self.parent = name, [], None
                self.wtm = [[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, z]]
        class Skeleton:
            nodes = [Node(f"bone_wheel_{s}_0{i}", x, 0.4, z) for s, z in (("l", 1.4), ("r", -1.4)) for i, x in enumerate((2, 0, -2))]
            def getNodeByName(self, name): return None
            def getNodes(self): return self.nodes
        lua = generateLua("wt_x", "x", "models/wt_glide/x.mdl", Skeleton(), None, options = {"mass": 40000, "singleFlow": False})
        # wheels at 16 units: mounts sit the bump travel (9) higher; springs carry the weight with 5 units of sag
        self.assertIn("CreateWheel(Vector(80.0, 56.0, 25.0)", lua)
        self.assertIn("SetSuspensionLength(14.0)", lua)
        self.assertIn("SetSpringStrength(12000)", lua) # 40000 kg * 9 / (6 wheels * 5 units)
        self.assertIn("ENT.WTSingleFlow = false", lua)

    def test_wheeled_vehicle_steers_its_axles(self):
        class Node:
            def __init__(self, name, pos, parent = None):
                self.name, self.children, self.parent = name, [], parent
                self.wtm = [[1, 0, 0, pos[0]], [0, 1, 0, pos[1]], [0, 0, 1, pos[2]]]
                if parent: parent.children.append(self)
        nodes = []
        for s, z in ("l", 1.0), ("r", -1.0):
            for i, x, back in ((1, 2.0, ""), (3, -1.0, "back_")):
                susp = Node(f"bone_suspension_{s}_{back}{i:02d}", (x, 0.5, z * 0.5))
                wheel = Node(f"bone_wheel_{s}_{back}{i:02d}", (x, 0.6, z), susp)
                nodes += [susp, wheel, Node(f"wheel_{s}_{i:02d}", (x, 0.6, z * 1.2), wheel)]
        class Skeleton:
            def getNodeByName(self, name): return None
            def getNodes(self): return nodes
        blk = {"VehiclePhys": {"mechanics": {"tracked": False}, "suspension": {
            "steeringNodes": {"wheel_l_01": "bone_wheel_l_01", "wheel_r_01": "bone_wheel_r_01"},
            "steeringDeflection": {"wheel_l_01": 27.0, "wheel_r_01": 27.0, "steeringTau": 1e6}}}}
        lua = generateLua("wt_x", "x", "models/wt_glide/x.mdl", Skeleton(), blk)

        self.assertEqual(lua.count("steerMultiplier = 1.0}"), 2)
        self.assertEqual(lua.count("steerMultiplier = 0.0}"), 2) # the trailing-arm back wheels are found too
        self.assertIn("SetMaxSteerAngle(27.0)", lua)
        self.assertIn("ENT.CanTurnInPlace = false", lua)
        self.assertNotIn("surfaceResistance", lua) # tyres keep Glide's rolling resistance
        self.assertIn('{spin = "wheel_l_01", steer = "bone_wheel_l_01", wheel = 1, angle = 27.0}', lua)
        self.assertIn('{spin = "wheel_r_03", steer = "bone_wheel_r_back_03", wheel = 4, angle = 0.0}', lua)
        self.assertIn('{bone = "bone_suspension_l_back_03", wheel = 2}', lua)

    def test_lua_lists_track_materials(self):
        class Skeleton:
            def getNodeByName(self, name): return None
            def getNodes(self): return []
        lua = generateLua("wt_x", "x", "models/wt_glide/x.mdl", Skeleton(), None, {"l": (["m"], 0.05), "r": (["m_r"], 0.05)})
        self.assertIn("GetSpawnColor", lua)
        # no wheels in this skeleton, so no track entries can be bound to a wheel
        self.assertNotIn('"models/wt_glide/x/m"', lua)

    def test_gearbox_from_blk(self):
        blk = {"VehiclePhys": {
            "engine": {"horsePowers": 1250.0, "maxRPM": 3000.0, "minRPM": 1500.0, "type": "gasturbine"},
            "mechanics": {"gearRatios": {"ratio": [-6.36, -2.5, 0.0, 4.38, 3.5, 1.0]}},
        }}
        fwd, rev, force, spec = gearbox(blk, {"maxFwdSpeed": 75.0, "maxRevSpeed": 10.0})
        self.assertEqual(fwd, [4.38, 3.5, 1.0])
        self.assertEqual(len(rev), 2)
        self.assertAlmostEqual(rev[-1], 7.5)
        self.assertAlmostEqual(rev[0] / rev[1], 6.36 / 2.5, places=4)
        self.assertAlmostEqual(force, 1250 * 745.7 / (75 / 3.6)) # rated power at top speed
        self.assertEqual(spec["minRPM"], 1500.0)
        self.assertEqual(spec["maxRPM"], 3000.0)
        self.assertEqual(spec["torqFormula"], (-0.144, -0.819, 1.963))

        # No-blk fallback keeps clean default gears & diesel torque curve
        fbFwd, fbRev, fbForce, fbSpec = gearbox(None, {"maxFwdSpeed": 60.0, "maxRevSpeed": 15.0})
        self.assertEqual(fbFwd, [3.0])
        self.assertEqual(fbRev, [12.0])
        self.assertIsNone(fbForce)
        self.assertEqual(fbSpec["torqFormula"], (-1.30, 1.85, 0.45))

    def test_bind_node_from_inverse_bind_matrix(self):
        class Node:
            def __init__(self, name, pos, parent = None):
                self.name, self.parent = name, parent
                self.wtm = [[1, 0, 0, pos[0]], [0, 1, 0, pos[1]], [0, 0, 1, pos[2]], [0, 0, 0, 1]]
        bone = Node("bone_wheel_l_01", (2.17, 0.4, 1.4))
        nodes = (Node("", (0, 0, 0)), bone, Node("wheel_l_01", (2.17, 0.4, 1.4), bone))
        # War Thunder's Y-up bones are axis-permuted: rows are the bone axes, then the translation
        rows = ((0, 0, 1), (0, 1, 0), (1, 0, 0))
        t = tuple(-sum(rows[k][j] * (2.17, 0.4, 1.4)[k] for k in range(3)) for j in range(3))

        self.assertIs(bindNode(nodes, (*rows, t)), bone) # the coincident child loses to its parent
        self.assertIs(bindNode(nodes, ((1, 0, 0), (0, 1, 0), (0, 0, 1), (0, 0, 0))), nodes[0])

    def test_skin_uses_native_ids_for_coincident_control_bones(self):
        from unittest.mock import patch
        from types import SimpleNamespace as NS
        from parse.realres import DynModel
        identity = ((1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1))
        rotated = ((0, -1, 0, 0), (1, 0, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1))
        fixed, moving = NS(idx=46, name='casing', wtm=identity), NS(idx=349, name='stick_ailerons', wtm=rotated)
        skeleton = NS(getNodes=lambda: [fixed, moving],
                      getNodeByName=lambda name: {'casing': fixed, 'stick_ailerons': moving}.get(name))
        dyn = NS(geomNodeTree=skeleton, _DynModel__skinNodes={57: 0, 59: 1},
                 _DynModel__nodeNames=['casing', 'stick_ailerons'])
        model = Model('skin')
        model.newObject('skin', skinned=True).faces = [(0, 1, 2)]
        model.appendVerts([(1, 0, 0)] * 3, [(0, 0)] * 3, scale=False)
        inverse_bind = ((1, 0, 0), (0, 1, 0), (0, 0, 1), (0, 0, 0))
        mesh = NS(boneOrgTms=[[inverse_bind, inverse_bind]], boneNodeIds=[[59, 57]])
        vertex_data = [(NS(getSkin=lambda: [((0, .75), (1, .25))] * 3), 0)]
        with patch('parse.realres.bindNode', side_effect=AssertionError('Must use native IDs')):
            DynModel._DynModel__applySkin(dyn, model, mesh, vertex_data)
        self.assertEqual(model.skin[0], ((349, .75), (46, .25)))
        self.assertEqual(len(model.skin), 3)
        for index in range(3):
            self.assertEqual(model.getVertex(index), (.25, .75, 0))

    def test_smd_writes_vertex_weights(self):
        smd = SMD("x", "x")
        tri = smd.newTriangle("m", ((0, 0, 0),) * 3, ((0, 0),) * 3)
        tri.links = (((1, 0.25), (3, 0.75)), None, ((2, 1.0),))
        lines = smd.getString().split("\n")

        self.assertTrue(lines[2].endswith(" 2 1 0.250000 3 0.750000"))
        self.assertEqual(len(lines[3].split()), 9)
        self.assertTrue(lines[4].endswith(" 1 2 1.000000"))

    def test_turret_limits_table_and_tilt_and_yaw_clamp(self):
        from math import sin, cos, radians
        blk = {"commonWeapons": {"Weapon": [{
            "limits": {"yaw": (-180.0, 180.0), "pitch": (-5.0, 13.0)},
            "limitsTable": {
                "lim1": (-180.0, -135.0, -1.5, 13.0),
                "lim2": [(-135.0, -120.0, -2.5, 13.0), (-120.0, 125.0, -5.0, 13.0)],
                "lim3": (125.0, 180.0, -1.5, 13.0),
            },
        }]}}
        _, _, _, _, table = turretLimits(blk["commonWeapons"]["Weapon"][0])
        self.assertEqual(len(table), 4)
        self.assertEqual(table[0], (-180.0, -135.0, -1.5, 13.0))

        rad = radians(1.66)
        class Node:
            def __init__(self, name):
                self.name, self.children, self.parent = name, [], None
                self.wtm = [[cos(rad), sin(rad), 0, 0], [-sin(rad), cos(rad), 0, 1.5], [0, 0, -1, 0]]
        nodes = [Node("bone_turret"), Node("bone_gun")]
        class Skeleton:
            def getNodeByName(self, name): return next((n for n in nodes if n.name == name), None)
            def getNodes(self): return nodes
        lua = generateLua("wt_x", "x", "models/wt_glide/x.mdl", Skeleton(), blk)
        self.assertIn("1.660 * math.cos(math.rad(wt_yaw))", lua)
        self.assertIn("if wt_yaw >= lim[1] and wt_yaw <= lim[2] then", lua)
        self.assertIn("gun_pitch[1] = turret_ang[1] - 1.660 * math.cos(math.rad(turret_ang[2]))", lua)
        self.assertIn("ang[2] = -(turret_ang[1] - 1.660 * math.cos(math.rad(turret_ang[2])))", lua)
        self.assertIn("BoneTurretAngles(turret_ang[2])", lua)
        self.assertIn("TurretAngles(turret_ang[2])", lua)
        self.assertIn("self:SetRenderBounds(mins, maxs)", lua)
        self.assertIn("self:MarkShadowAsDirty()", lua)

        casemate = {"commonWeapons": {"Weapon": [{"limits": {"yaw": (-3.0, 7.0), "pitch": (-3.0, 22.0)}}]}}
        lua_cm = generateLua("wt_cm", "cm", "models/wt_glide/cm.mdl", Skeleton(), casemate)
        self.assertIn("local yaw_min, yaw_max = -7.0, 3.0", lua_cm)

    def test_tracked_uses_middle_wheel_and_caps_forward_traction(self):
        class Node:
            def __init__(self, name, x, y, z):
                self.name, self.children, self.parent = name, [], None
                self.wtm = [[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, z]]
        for b in ("wheel_l_drive", "wheel_r_drive", "wheel_l_front", "wheel_r_front", "wheel_l_back", "wheel_l_top_01", "wheel_r_top_04"):
            self.assertIn(b, GLIDE_KEEP_BONES)
        nodes = [Node(f"bone_wheel_{s}_0{i}", x, 0.4, z) for s, z in (("l", 1.4), ("r", -1.4)) for i, x in enumerate((2, 0, -2))]
        nodes += [
            Node("wheel_l_drive", -2.5, 0.6, 1.4),
            Node("wheel_r_drive", -2.5, 0.6, -1.4),
            Node("wheel_l_front", 2.5, 0.6, 1.4),
            Node("wheel_l_top_01", 0.5, 0.8, 1.4),
        ]
        class Skeleton:
            def getNodeByName(self, name): return next((n for n in nodes if n.name == name), None)
            def getNodes(self): return nodes
        lua = generateLua("wt_x", "x", "models/wt_glide/x.mdl", Skeleton(), None,
                          {"l": (["m"], 0.05), "r": (["m_r"], 0.05)}, options = {"mass": 40000})
        # middle unsteered road wheels (2 and 5), not steered corner wheels (1 and 4)
        self.assertEqual(lua.count("self:CreateWheel("), 6)
        self.assertIn('{wheel = 2, scale =', lua)
        self.assertIn('{wheel = 5, scale =', lua)
        self.assertIn('{spin = "bone_wheel_l_01", steer = "bone_wheel_l_01", wheel = 2, angle = 0.0}', lua)
        self.assertIn('{spin = "bone_wheel_r_01", steer = "bone_wheel_r_01", wheel = 5, angle = 0.0}', lua)
        self.assertIn('{spin = "wheel_l_drive", steer = "", wheel = 2, angle = 0.0}', lua)
        self.assertIn('{spin = "wheel_l_front", steer = "", wheel = 2, angle = 0.0}', lua)
        self.assertIn('{spin = "wheel_l_top_01", steer = "", wheel = 2, angle = 0.0}', lua)
        self.assertIn('{spin = "wheel_r_drive", steer = "", wheel = 5, angle = 0.0}', lua)
        wheeled_lua = generateLua("wt_w", "w", "models/wt_glide/w.mdl", Skeleton(), {"VehiclePhys": {"mechanics": {"tracked": False}}})
        self.assertNotIn("wheel_l_drive", wheeled_lua)
        # 40000 kg -> massScale 2.0, 6 wheels -> perWheel 1.0 -> 16000 * 2.0 * 1.0 = 32000 (~0.53g)
        self.assertIn("SetForwardTractionMax(32000)", lua)
        self.assertIn("if w:GetRPM() < -max_rpm then w:SetRPM(-max_rpm) end", lua)
        self.assertIn("w.state.traceData.mins = Vector(-s, -s, 0)", lua)
        self.assertIn("function ENT:EngineThink(dt, self_tbl)", lua)
        self.assertIn("function ENT:UpdateSteering(dt, self_tbl)", lua)

        six = [Node(f"bone_wheel_{s}_{i:02d}", x, 0.4, z) for s, z in (("l", 1.4), ("r", -1.4)) for i, x in enumerate((3, 2, 1, 0, -1, -2), 1)]
        six_lua = generateLua("wt_x6", "x6", "models/wt_glide/x6.mdl",
            type("S", (), {"getNodeByName": lambda self, n: None, "getNodes": lambda self: six})(),
            {"VehiclePhys": {"mechanics": {"neutralGearRatio": 7.5, "gearRatios": {"ratio": [-6.0, 0.0, 7.5, 0.8]}}}})
        self.assertEqual(six_lua.count("steerMultiplier = 0.5}):SetSoundsEnabled(false)"), 2)
        self.assertEqual(six_lua.count("steerMultiplier = -0.5}):SetSoundsEnabled(false)"), 2)
        # 6-wheel sides pick the unsteered middle wheel (index 3 -> wheels 4 and 10), not i=1 (steerMultiplier=0.5)
        self.assertIn('{spin = "bone_wheel_l_01", steer = "bone_wheel_l_01", wheel = 4, angle = 0.0}', six_lua)
        self.assertIn('{spin = "bone_wheel_r_01", steer = "bone_wheel_r_01", wheel = 10, angle = 0.0}', six_lua)
        self.assertIn("function ENT:SwitchGear(index, cooldown)", six_lua)
        self.assertIn("function ENT:AutoGearSwitch(throttle, self_tbl)", six_lua)
        self.assertIn("local WT_NEUTRAL_RATIO = 7.50", six_lua)
        self.assertIn("local ratio = self_tbl.isTurningInPlace and WT_NEUTRAL_RATIO or (ratios and ratios[gear] or 1)", six_lua)
        self.assertIn("if self_tbl.WTTracked and self_tbl.isTurningInPlace then", six_lua)
        self.assertNotIn("if self_tbl.WTTracked and self_tbl.isTurningInPlace and self_tbl.WTSingleFlow then", six_lua)
        self.assertIn("state.sideTractionMult = state.sideTractionMult * 0.15", six_lua)
        self.assertLess(six_lua.index("if w:GetRPM() < -max_rpm then"), six_lua.index("av_sum[side] = av_sum[side] + w.state.angularVelocity"))

    def test_tank_mass_center_and_qc_emission(self):
        from types import SimpleNamespace as NS
        blk = {"VehiclePhys": {"Mass": {"CenterOfGravity": (0.15, 0.50, 0.00), "CenterOfGravityClampY": (0.0, 0.6)}}}
        self.assertEqual(tankMassCenter(blk), (6.0, 0.0, 20.0))
        clampedBlk = {"VehiclePhys": {"Mass": {"CenterOfGravity": (0.15, 2.0, 0.00), "CenterOfGravityClampY": (0.0, 0.8)}}}
        self.assertEqual(tankMassCenter(clampedBlk), (6.0, 0.0, 32.0))

        nodes = [
            NS(name="bone_wheel_l_01", wtm=[[1, 0, 0, 1.0], [0, 1, 0, 0.4], [0, 0, 1, 1.4]]),
            NS(name="bone_wheel_r_01", wtm=[[1, 0, 0, -0.5], [0, 1, 0, 0.4], [0, 0, 1, -1.4]]),
        ]
        skeleton = NS(getNodes=lambda: nodes, getNodeByName=lambda n: None)
        mc = tankMassCenter(None, skeleton)
        self.assertEqual(mc, (10.0, 0.0, 16.0))

        col = NS(name="tank_col", getSurfaceProp=lambda: "metal")
        smdl = SourceModel("tank", Model("tank"), collision=col)
        smdl.massCenter = (6.0, 0.0, 20.0)
        qc = smdl.getQC("wt_glide", {"hull": ["hull"]})
        self.assertIn("$collisionmodel \"tank_col.smd\"\n{\n\t$automass\n\t$concave\n\t$masscenter 6.00 0.00 20.00\n}", qc)

    def test_wt_suspension_autofill_dialog_and_lua(self):
        from PyQt5.QtWidgets import QApplication
        from gui.glideOptionsDialog import GlideOptionsDialog
        from types import SimpleNamespace as NS

        blk = {
            "maxFwdSpeed": 75.0,
            "maxRevSpeed": 34.0,
            "VehiclePhys": {
                "Mass": {"TakeOff": 55000.0},
                "mechanics": {"neutralGearRatio": 7.5},
                "suspension": {
                    "suspensionOffsets": (-0.12, -0.12, 0.20),
                    "dampeningRelaxationRatio": 0.40,
                    "dampeningCompressionRatio": 0.15,
                },
            },
        }
        self.assertEqual(tankSuspension(blk), (12.0, 20.0, 71.8))
        self.assertEqual(tankSuspension(blk, 14), (12.0, 20.0, 75.5))
        opts = defaultOptions(blk)
        self.assertEqual(opts["suspensionSag"], 12.0)
        self.assertEqual(opts["suspensionDamping"], 71.8)

        app = QApplication.instance() or QApplication([])
        dlg = GlideOptionsDialog(None, opts, "ztz_99a")
        self.assertAlmostEqual(dlg.spins["suspensionSag"].value(), 12.0, places=1)
        self.assertAlmostEqual(dlg.spins["suspensionDamping"].value(), 71.8, places=1)
        self.assertIn("5–9 cm", dlg.suspensionHint.text())
        self.assertIn("70–100%", dlg.suspensionHint.text())
        self.assertIn("5–9 cm", dlg.spins["suspensionSag"].toolTip())
        self.assertIn("70–100%", dlg.spins["suspensionDamping"].toolTip())
        self.assertFalse(dlg.suspensionHint.isHidden())
        dlg.vehicleType.setCurrentIndex(1)
        self.assertTrue(dlg.suspensionHint.isHidden())
        dlg.vehicleType.setCurrentIndex(0)
        out = dlg.options()
        self.assertAlmostEqual(out["suspensionSag"], 12.0, places=1)
        self.assertAlmostEqual(out["suspensionDamping"], 71.8, places=1)

        nodes = [NS(name=f"bone_wheel_{s}_{i:02d}", wtm=[[1, 0, 0, x], [0, 1, 0, 0.45], [0, 0, 1, z]], children=[], parent=None)
                 for s, z in (("l", 1.4), ("r", -1.4)) for i, x in enumerate((2.5, 1.5, 0.5, -0.5, -1.5, -2.5), 1)]
        skeleton = NS(getNodes=lambda: nodes, getNodeByName=lambda n: None)
        lua = generateLua("wt_ztz_99a", "ZTZ-99A", "models/wt_glide/ztz_99a.mdl", skeleton, blk, options=out)
        self.assertIn("local WHEEL_LIFT = 8.0", lua)
        self.assertIn("suspension_pos[2] = Clamp(self:GetWheelOffset(s.wheel) + WHEEL_LIFT, -VISUAL_DROOP, VISUAL_BUMP)", lua)
        self.assertIn("self:SetSuspensionLength(12.8)", lua)
        self.assertIn("self:SetSpringStrength(7813)", lua)
        self.assertIn("self:SetSpringDamper(66896)", lua)
        self.assertNotIn("OnSimulatePhysics", lua)
        self.assertNotIn("WHEEL_DROOP", lua)

    def test_cog_suspension_balance_and_non_cvt_gearbox_and_shell(self):
        import tempfile
        from types import SimpleNamespace as NS
        from util.glide import compileShellModel

        # Off-center front-heavy 8x8 wheeled IFV (like CM34)
        nodes = [
            NS(name=f"bone_wheel_{s}_{i:02d}", wtm=[[1, 0, 0, x], [0, 1, 0, 0.55], [0, 0, 1, z]], children=[], parent=None)
            for s, z in (("l", 1.1), ("r", -1.1)) for i, x in enumerate((2.25, 0.75, -0.75, -2.25), 1)
        ]
        skeleton = NS(getNodes=lambda: nodes, getNodeByName=lambda n: None)
        cm34 = {
            "VehiclePhys": {
                "Mass": {"TakeOff": 25000.0, "CenterOfGravity": (0.6, 1.4, 0.0)},
                "engine": {"horsePowers": 450.0, "minRPM": 600.0, "maxRPM": 2600.0, "rpmTau": 1.2},
                "mechanics": {
                    "tracked": False, "driveGearRadius": 0.55, "mainGearRatio": 1.0, "sideGearRatio": 1.0,
                    "gearRatios": {"ratio": [-10.0, -4.5, 0.0, 11.0, 6.5, 4.0, 2.5, 1.5, 1.0]},
                },
                "suspension": {
                    "suspensionOffsets": (-0.12, -0.12, 0.12),
                    "dampeningCompressionRatio": 0.05,
                    "dampeningRelaxationRatio": 0.15,
                    "driven": {"bone_wheel_l_01": True, "bone_wheel_l_02": True, "bone_wheel_l_03": True, "bone_wheel_l_04": True,
                               "bone_wheel_r_01": True, "bone_wheel_r_02": True, "bone_wheel_r_03": True, "bone_wheel_r_04": True},
                },
            },
            "commonWeapons": {"Weapon": [{
                "blk": "gamedata/weapons/groundmodels_weapons/30mm_mk44_bushmaster.blk",
                "shotFreq": 3.33,
                "recoilOffset": 0.09,
                "speedYaw": 55.0,
                "speedPitch": 20.0,
                "weaponBlk": {
                    "bulletsCartridge": 210,
                    "reloadTime": 10.0,
                    "bullet": {"caliber": 0.03, "speed": 1480.0, "mass": 0.19, "bulletType": "apds_autocannon"},
                    "30mm_mk258": {"bullet": {"caliber": 0.03, "speed": 1430.0, "mass": 0.19, "bulletType": "apds_fs_long_tank"}},
                },
            }]},
        }

        # CoG height capped for anti-rollover stability; wheel load factors balance front-heavy CoG exactly
        mc = tankMassCenter(cm34, skeleton)
        self.assertAlmostEqual(mc[0], 24.0, places=1)
        self.assertLessEqual(mc[2], 34.0)
        wheels = [
            (n.name, (n.wtm[0][3] * 40.0, n.wtm[2][3] * 40.0, n.wtm[1][3] * 40.0), 0, 4, n)
            for n in nodes
        ]
        factors = wheelLoadFactors(wheels, mc)
        self.assertAlmostEqual(sum(factors), len(wheels), places=2)
        self.assertGreater(factors[0], factors[3]) # front springs stronger than rear springs

        # Shell mesh resolution & compilation
        self.assertEqual(resolveShellMesh({"bulletType": "apds_fs_long_tank"}), "tank_shell_apdsfs_long")
        self.assertEqual(resolveShellMesh({"bulletType": "apds_fs_long_tank"}, 30.0), "ac_apdsfs")
        self.assertEqual(resolveShellMesh({"modelName": "tank_bullet_heat"}), "tank_shell_heat")
        stats = tankCannonStats(cm34, upgraded=True)
        self.assertEqual(stats["mesh"], "ac_apdsfs")
        self.assertTrue(stats["isAutocannon"])
        self.assertTrue(stats["isKinetic"])
        self.assertFalse(stats["isSmallBlast"])
        self.assertEqual(stats["blastRadius"], 0)
        self.assertEqual(stats["maxAmmo"], 210)
        self.assertLess(stats["recoilForce"], 10.0) # 30mm autocannon has light recoil

        # Explosive HE shell keeps non-zero blastRadius and isKinetic == False
        heTank = {
            "commonWeapons": {"Weapon": [{
                "blk": "gamedata/weapons/groundmodels_weapons/125mm_2a46.blk",
                "shotFreq": 0.14,
                "weaponBlk": {"bullet": {"caliber": 0.125, "speed": 850.0, "mass": 23.0, "explosiveMass": 3.4, "bulletType": "he_frag_tank"}},
            }]},
        }
        heStats = tankCannonStats(heTank, upgraded=False)
        self.assertFalse(heStats["isKinetic"])
        self.assertFalse(heStats["isSmallBlast"])
        self.assertGreater(heStats["blastRadius"], 250)

        class Mat:
            def __init__(self, name): self._name = name
            def getName(self): return self._name
            def setName(self, name): self._name = name

        shellMdl = Model("ac_apdsfs", materials=(Mat("shell_mat"),))
        sObj = shellMdl.newObject("@root")
        sObj.appendMaterial("shell_mat")
        # 2.0m x 0.25m raw shell (8:1 dart) -> scaled to 30mm caliber = 0.03m x 0.24m -> ~1.2u x 9.6u in SMD
        shellMdl.appendVerts([(0, 0, 0), (0, 0.25, 0), (2.0, 0, 0.25)], [(0, 0), (1, 0), (0, 1)], scale=False)
        sObj.appendFace((0, 1, 2))
        stats["shellModel"] = shellMdl
        stats["matMap"] = {"shell_mat": "shell_shell_mat"}
        with tempfile.TemporaryDirectory() as d:
            qc = Path(d) / "cn_cm_34.qc"
            qc.write_text('$modelname "wt_glide/cn_cm_34.mdl"\n$cdmaterials "models/wt_glide/cn_cm_34"\n')
            targets = compileShellModel(qc, stats)
            self.assertEqual([name for _, name in targets], ["cn_cm_34_shell"])
            self.assertEqual(stats["projModel"], "models/wt_glide/cn_cm_34_shell.mdl")
            smdText = (Path(d) / "cn_cm_34_shell.smd").read_text()
            self.assertIn("shell_shell_mat", smdText)
            # Verify SMD vertices are scaled once (real Source units: ~9.6u long, NOT 39.37x oversized)
            coords = [tuple(map(float, line.split()[1:4])) for line in smdText.splitlines() if line.startswith("0 ") and len(line.split()) >= 9]
            maxX = max(c[0] for c in coords) - min(c[0] for c in coords)
            maxY = max(c[1] for c in coords) - min(c[1] for c in coords)
            self.assertGreater(maxX, 5.0)
            self.assertLess(maxX, 15.0)
            self.assertLess(maxY, 3.0)

        lua = generateLua("wt_cn_cm_34", "CM34", "models/wt_glide/cn_cm_34.mdl", skeleton, cm34, shell=stats)
        # Non-CVT WT gearbox with multi-reverse, quadratic torque curve, & anti-hunting lower-gear RPM hysteresis
        self.assertIn("[-2] =", lua)
        self.assertIn("[-1] =", lua)
        self.assertIn("[6] =", lua)
        self.assertIn("function ENT:IsReversing()", lua)
        self.assertIn("function ENT:AutoGearSwitch(throttle, self_tbl)", lua)
        self.assertIn("lower_rpm <= lower_max_rpm", lua)
        self.assertIn("self_tbl.wtShiftLockUntil = now + 0.35", lua)
        self.assertIn("WT_TORQ_A * x * x + WT_TORQ_B * x + WT_TORQ_C", lua)
        self.assertNotIn("maxTorque * self:GetMaxRPM() / math.max", lua)
        # Suspension CoG load balancing & native WT shell model & kinetic non-explosive impact & recoil
        self.assertIn("function ENT:UpdateWheelParameters()", lua)
        self.assertIn("function ENT:UpdatePowerDistribution()", lua)
        self.assertIn('Model = "models/wt_glide/cn_cm_34_shell.mdl"', lua)
        self.assertIn("IsKinetic = true", lua)
        self.assertIn("ENT.TurretBlastRadius = 0", lua)
        self.assertIn('util.Effect("MetalSpark", spark, true, true)', lua)
        self.assertIn('self:SetNW2Float("WTRecoilTime", now)', lua)
        self.assertIn('self:GetNW2Float("WTRecoilTime", -10)', lua)
        self.assertIn("local POWERED_PITCH_SPEED = 20.0", lua)
        # Rice GMod Lua Style Guidelines: no timer.Simple/timer.Create, no C-style logical ops
        self.assertNotIn("timer.Simple", lua)
        self.assertNotIn("timer.Create", lua)
        self.assertNotIn("!=", lua)
        self.assertNotIn("&&", lua)
        self.assertNotIn("||", lua)

    def test_muzzle_emitter_01_smoke_rack_turret_impact_materials_reload_guard_and_roof_mg_bones(self):
        from types import SimpleNamespace as NS

        def mkNode(name, pos):
            return NS(name=name, parent=None, children=[], wtm=[[1, 0, 0, pos[0]], [0, 1, 0, pos[1]], [0, 0, 1, pos[2]], [0, 0, 0, 1]])

        nodes = [
            mkNode("bone_turret", (0.0, 2.0, 0.0)),
            mkNode("bone_gun", (0.5, 2.2, 0.0)),
            mkNode("bone_gun_barrel", (1.0, 2.2, 0.0)),
            mkNode("emtr_gun_flame_01", (3.0, 2.2, 0.0)),
            mkNode("bone_mg_aa_h", (-0.3, 2.8, 0.2)),
            mkNode("bone_mg_aa_v", (-0.3, 2.9, 0.2)),
            mkNode("bone_wheel_l_01", (2.0, 0.5, 1.0)),
            mkNode("bone_wheel_r_01", (2.0, 0.5, -1.0)),
            mkNode("bone_wheel_l_02", (-2.0, 0.5, 1.0)),
            mkNode("bone_wheel_r_02", (-2.0, 0.5, -1.0)),
        ]
        byName = {n.name: n for n in nodes}
        skeleton = NS(getNodeByName=lambda k: byName.get(k), getNodes=lambda: nodes)

        blk = {
            "VehiclePhys": {"Mass": {"TakeOff": 24000.0}, "mechanics": {"tracked": False, "gearRatios": {"ratio": [-3.0, 0.0, 4.0, 1.0]}}},
            "commonWeapons": {"Weapon": [
                {
                    "blk": "gamedata/weapons/groundmodels_weapons/30mm_bushmaster.blk",
                    "emitter": "bone_gun_barrel",
                    "shotFreq": 3.33,
                    "turret": {"head": "bone_turret", "gun": "bone_gun"},
                    "weaponBlk": {
                        "bulletsCartridge": 70,
                        "reloadTime": 10.0,
                        "bullet": {"caliber": 0.03, "speed": 1405.0, "mass": 0.25, "bulletType": "apds_fs_long_tank"},
                    },
                },
                {
                    "triggerGroup": "machinegun",
                    "blk": "gamedata/weapons/groundmodels_weapons/7_62mm_m240.blk",
                    "emitter": "bone_mg_aa_v",
                    "turret": {"head": "bone_mg_aa_h", "gun": "bone_mg_aa_v"},
                },
            ]},
        }

        # 1. Roof MG unnumbered bones & turret_01 preserved in GLIDE_KEEP_BONES & tankKeepBones
        self.assertIn("bone_mg_aa_h", GLIDE_KEEP_BONES)
        self.assertIn("bone_mg_aa_v", GLIDE_KEEP_BONES)
        self.assertIn("bone_turret_01", GLIDE_KEEP_BONES)
        self.assertIn("emtr_gun_flame_01", GLIDE_KEEP_BONES)
        kept = tankKeepBones(blk)
        self.assertIn("bone_mg_aa_h", kept)
        self.assertIn("bone_mg_aa_v", kept)

        smoke = {
            "rackModel": "models/wt_glide/test_smoke_rack.mdl",
            "projModel": "models/wt_glide/test_smoke.mdl",
            "emitters": [{"pos": (20.0, 16.0, 8.0), "dir": (0.8, 0.2, 0.5), "turret": True}],
            "bodygroups": [(0, 1)],
            "salvo": 1,
            "salvoDelay": 0.1,
            "reloadTime": 10.0,
            "speed": 640.0,
            "activateTime": 0.75,
            "burstTime": 0.75,
            "burstDistance": 480.0,
            "airburst": True,
            "smokeTime": 20.0,
            "smokeRadius": 300.0,
        }
        sounds = {"reload": ("wt_glide/test/reload.wav", 6.0)}
        lua = generateLua("wt_test_ifv", "Test IFV", "models/wt_glide/test.mdl", skeleton, blk, sounds=sounds, smoke=smoke)

        # 2. Muzzle resolved to emtr_gun_flame_01 (X=3.0m -> 120u, offset from gun X=0.5m -> 100.0u), NOT bone_gun_barrel (X=1.0m -> 20.0u)
        self.assertIn("Vector(100.0", lua)
        self.assertNotIn("Vector(20.0, 0.0, 0.0)", lua)

        # 3. Smoke rack rotates bone_turret explicitly in ENT:Draw without broken EF_BONEMERGE
        self.assertNotIn("EF_BONEMERGE", lua)
        self.assertIn('self.wtSmokeRackTurretBone = self.wtSmokeRack:LookupBone("bone_turret")', lua)
        self.assertIn("self.wtSmokeRack:ManipulateBoneAngles(self.wtSmokeRackTurretBone", lua)

        # 4. Surface-specific kinetic impact sounds (not always metal)
        self.assertIn("physics/surfaces/sand_impact_bullet", lua)
        self.assertIn("physics/concrete/concrete_impact_bullet", lua)
        self.assertIn("physics/wood/wood_solid_impact_bullet", lua)
        self.assertIn("physics/glass/glass_impact_bullet", lua)
        self.assertIn("physics/flesh/flesh_impact_bullet", lua)
        self.assertIn("ambient/water/water_splash", lua)

        # 5. Autocannon reload sound guarded so it only plays on belt reload, not every shot
        self.assertIn("if weapon.MaxAmmo == 0 or (weapon.ammo or 0) <= 1 then", lua)
        self.assertIn("self.wtReloadSoundAt = CurTime() + 6.00", lua)

        # 6. Roof MG bones animated independently
        self.assertIn('self.mgYawBone = self:LookupBone("bone_mg_aa_h")', lua)
        self.assertIn('self.mgPitchBone = self:LookupBone("bone_mg_aa_v")', lua)
        self.assertIn("if IsValid(mg) and (self.mgYawBone or self.mgPitchBone) and self.currentTurretAng then", lua)


class WTSoundTest(unittest.TestCase):
    def test_steady_engine_excludes_ignition_but_keeps_nested_loops(self):
        import numpy as np
        from types import SimpleNamespace as NS
        from util.wtsound import Renderer
        loop = NS(kind='WAIB', loop=-1, pitch=0, autoPitchParam=None)
        shot = NS(kind='WAIB', loop=0, pitch=0, autoPitchParam=None)
        nested = NS(kind='EVIB', loop=0, event='child')
        bank = NS(instruments={'loop': loop, 'shot': shot, 'nested': nested},
                  pcm=lambda i: np.ones(32, np.float32), events={'child': object()})
        renderer = Renderer(bank, steadyLoops=True)
        self.assertEqual(len(renderer.instrument('shot')), 0)
        self.assertEqual(len(renderer.instrument('loop')), 32)
        renderer.event = lambda *args: np.ones(17)
        self.assertEqual(len(renderer.instrument('nested')), 17)
        self.assertEqual(len(Renderer(bank).instrument('shot')), 32)

    def test_sound_events_and_reload(self):
        from util.glide import soundEvents, cannonReload, firstWeapon
        blk = {
            "sound": {"EngineName": "engine_t80", "TrackSoundName": "tracks_mbt", "turret_turn": "turret_turn_servo"},
            "commonWeapons": {"Weapon": [
                {"weaponBlk": {"sound_pathStudio": "ground/weapon/cannons", "sound": "125mm_2a46", "shotFreq": 0.16666}},
                {"triggerGroup": "coaxial", "weaponBlk": {"sound_pathStudio": "ground/weapon/mguns", "sound": "8mm_pkt"}},
            ]},
        }
        ev = soundEvents(blk)

        self.assertEqual(ev["engine"], "event:/ground/engines/t80/engine")
        self.assertEqual(ev["tracks"], "event:/ground/engines/tracks_mbt")
        self.assertEqual(ev["cannon"], "event:/ground/weapon/cannons/125mm_2a46")
        self.assertEqual(ev["coaxial"], "event:/ground/weapon/mguns/8mm_pkt")
        self.assertNotIn("machinegun", ev)
        self.assertAlmostEqual(cannonReload(firstWeapon(blk)), 6.0, 2)

    def test_ground_engine_alias_uses_sound_configuration(self):
        from util.glide import soundEvents
        blk = {"sound": {"EngineName": "engine_mctav6", "TrackSoundName": "tracks_wheels"}}
        cfg = {"engine_mctav6": {
            "outside": {"path": "ground/engines/mcta_v6", "eventFront": "", "eventBack": "engine"},
            "effects": {"path": "ground/engines/mcta_v6", "eventStart": "engine_start", "eventStop": "engine_stop"},
        }}
        events = soundEvents(blk, cfg)
        for role, name in (("engine", "engine"), ("start", "engine_start"), ("stop", "engine_stop")):
            self.assertEqual(events[role], f"event:/ground/engines/mcta_v6/{name}")
        self.assertEqual(events["tracks"], "event:/ground/engines/tracks_wheels")
        self.assertEqual(soundEvents(blk, {})["engine"], "event:/ground/engines/mctav6/engine")
        cfg["engine_mctav6"]["outside"] = {"path": "ground/engines/example", "eventFront": "front"}
        self.assertEqual(soundEvents(blk, cfg)["engine"], "event:/ground/engines/example/front")

    def test_hidden_nodes_pick_one_armor_kit(self):
        from util.glide import hiddenNodes
        blk = {"modifications": {
            "kit": {"effects": {"hideNodes": {"node": ["stock_a", "stock_b"]}}, "disableModEffects": {"hideNodes": {"node": "mod_a"}}},
            "other": {"effects": {}},
        }}

        self.assertEqual(hiddenNodes(blk, True), {"stock_a", "stock_b"})
        self.assertEqual(hiddenNodes(blk, False), {"mod_a"})
        self.assertEqual(hiddenNodes(None), set())

    def test_curve_controllers_follow_curve(self):
        from util.wtsound import segmentControllers, curveAt
        points = [(0, 0.2), (20, 1.0), (60, 0.5), (100, 0.0)]
        ctrl = segmentControllers(points, 0, 100, "volume")

        def glide(x): # engine_stream.lua: clamp, remap, multiply outputs of one type
            v = 1.0
            for a, b, _, lo, hi in ctrl:
                v *= lo + (hi - lo) * (min(max(x, a), b) - a) / (b - a)
            return v

        for x, _ in points:
            self.assertAlmostEqual(glide(x / 100), max(curveAt(points, x), 1e-4), 3)

    def test_auto_pitch(self):
        from util.wtsound import Renderer, Instrument
        bank = type("B", (), {"params": {b"p": ("rpm_result", 0, 100, 0)}})()
        i = Instrument()
        i.autoPitchParam, i.autoPitchRef, i.autoPitchMin = b"p", 80, 0.9
        r = Renderer(bank)

        self.assertAlmostEqual(r.autoPitch(i, 0), 0.9)
        self.assertAlmostEqual(r.autoPitch(i, 80), 1.0)
        self.assertAlmostEqual(r.autoPitch(i, 40), 0.95)

    def test_engine_rpm_variants_keep_layers_and_drive_gain_and_pitch(self):
        from types import SimpleNamespace
        from util.wtsound import engineLayers, Instrument, Event
        instrument, event = Instrument(), Event()
        instrument.kind, instrument.wave = "WAIB", b"wave"
        instrument.conditions = [(b"rpm", 20, 90)]
        instrument.autoPitchParam, instrument.autoPitchRef, instrument.autoPitchMin = b"rpm", 80, 0.5
        event.layouts = [b"layout"]
        bank = SimpleNamespace(events={b"event": event}, layouts={b"layout": (b"rpm", [b"loop"])},
            instruments={b"loop": instrument}, waves={b"wave": b"sample"},
            controllers={b"loop": [(b"ctrl", b"curve", 4)]}, controllerParam={b"ctrl": b"rpm"},
            curves={b"curve": [(0, 0), (100, 1)]}, busEffects={}, faders={})
        expected = None
        for name in ("rpm_result", "rpm_result_2c25", "rpm_result_t80", "rpm"):
            with self.subTest(name=name):
                bank.params = {b"rpm": (name, 0, 100, 0)}
                layers = engineLayers(bank, b"event")
                self.assertEqual(len(layers), 1) # default RPM=0 must not discard a running layer
                controls = layers[0][1]
                self.assertIn(("rpmFraction", 0, 1, "pitch", 0.5, 1.125), controls)
                self.assertIn(("rpmFraction", 0, 1, "volume", 1e-4, 1.0), controls)
                if expected is None:
                    expected = layers
                self.assertEqual(layers, expected)
        for name in ("Distance", "rpm_resultant"):
            bank.params = {b"rpm": (name, 0, 100, 0)}
            self.assertEqual(engineLayers(bank, b"event"), []) # unrelated parameters still use defaults

    def test_bus_gain_automation_replaces_static_and_adds_faders(self):
        from util.wtsound import Renderer, db
        p = b"p"
        bank = type("B", (), {
            "params": {p: ("Distance", 0, 100, 0)},
            "buses": {b"auto": 6.0, b"plain": -3.0},
            "busEffects": {b"plain": [b"fader"]},
            "faders": {b"fader": -16.0},
            "controllers": {b"auto": [(b"c", b"curve", 0)]},
            "controllerParam": {b"c": p},
            "curves": {b"curve": [(0.0, 6.0), (100.0, -42.0)]},
        })()
        r = Renderer(bank)

        self.assertAlmostEqual(r.busGain(b"auto"), db(6.0)) # the stored 6 dB is the curve value, not extra gain
        self.assertAlmostEqual(r.busGain(b"auto", skip = {p}), 1.0) # driven by Glide controllers instead
        self.assertAlmostEqual(r.busGain(b"plain"), db(-19.0))

    def test_sub_event_on_parameter(self):
        from util.wtsound import subEvent, Instrument, Event
        manual = Instrument()
        manual.kind, manual.event, manual.conditions = "EVIB", b"manual", [(b"np", 0.05, 1.0)]
        servo = Instrument()
        servo.kind, servo.conditions = "WAIB", [(b"vel", 0.2, 12.0)]
        turret = Event()
        turret.layouts = [b"l"]
        bank = type("B", (), {
            "events": {b"turret": turret, b"manual": Event()},
            "layouts": {b"l": (b"np", [b"servo", b"m"])},
            "instruments": {b"servo": servo, b"m": manual},
            "paramName": lambda self, g: {b"np": "no_power", b"vel": "velH"}.get(g, ""),
        })()

        self.assertEqual(subEvent(bank, b"turret", "no_power"), b"manual")
        self.assertIsNone(subEvent(bank, b"turret", "broken"))

    def test_manual_traverse_falls_back_without_game(self):
        from util.glide import manualTraverseSpeed, MANUAL_TRAVERSE
        self.assertEqual(manualTraverseSpeed("Z:/nowhere"), MANUAL_TRAVERSE)

    def test_build_fsb_rebases_sample_offsets(self):
        import struct
        from util.wtsound import buildFSB, _samples
        head = lambda: struct.pack("<Q", (12345 << 34) | (999 << 7) | 1) + struct.pack("<I", (8 << 1)) + b"x" * 8 # one 8 byte extra chunk
        fsb = buildFSB(b"FSB5" + b"\0" * 56, [("a", head(), b"A" * 40), ("b", head(), b"B" * 7)])
        out = _samples(fsb, 0)

        self.assertEqual([(n, d.rstrip(b"\0")) for n, _, d in out], [("a", b"A" * 40), ("b", b"B" * 7)])
        self.assertEqual(struct.unpack_from("<Q", out[1][1])[0] >> 34, 12345) # sample count kept


class AircraftTest(unittest.TestCase):
    def test_gear_duration_uses_flightmodel_not_animation_length(self):
        from util.glide import gearDuration
        self.assertAlmostEqual(gearDuration({"GearActuatorSpeed": 0.2}), 5)
        for speed in (0, -1, None, "bad", float("nan"), float("inf"), 1e-12):
            self.assertEqual(gearDuration({"GearActuatorSpeed": speed}, 2), 2)

    def test_native_volume_ramp_rows_and_bounds(self):
        from io import BytesIO
        from types import SimpleNamespace
        from unittest.mock import patch
        from PIL import Image
        from util.glide import jetVolumeRamps
        img = Image.new("RGB", (256, 64))
        for y in range(64):
            for x in range(256):
                img.putpixel((x, y), (x, y, 0))
        buf = BytesIO()
        img.save(buf, format="PNG")
        pack = SimpleNamespace(getPackedFiles=lambda: [SimpleNamespace(name="afterburneratlastex", getDDS=lambda: buf.getvalue())])
        with patch("parse.material.DDSxTexturePack2", return_value=pack):
            ramps = jetVolumeRamps("unused", {"rampTextureOffset": 4})
            self.assertEqual(ramps[0][0], [0, 16, 0])
            self.assertEqual(ramps[3][-1], [255, 19, 0])
            self.assertEqual(len(ramps[0]), 32)
            with self.assertRaises(ValueError):
                jetVolumeRamps("unused", {"rampTextureOffset": 16})

    def test_volume_and_weapon_audio_follow_vehicle_data(self):
        from types import SimpleNamespace
        from util.glide import generateAircraftLua, aircraftGuns
        node = SimpleNamespace(name="flare1", wtm=[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
        skeleton = SimpleNamespace(getNodes=lambda: [node], getNodeByName=lambda name: node if name == "flare1" else None)
        weapons = [{"trigger": "cannon", "emitter": "flare1", "blk": ref, "bullets": 150, "arcadeReload": 60,
                    "weaponBlk": {"shotFreq": 30, "bullet": {"caliber": 0.03}}} for ref in ("a.blk", "b.blk")]
        blk = {"fm": {}, "exhaustTexture": "models/test/exhaust", "builtinPreset": {"Weapon": weapons},
               "AfterBurner0": {"volumetricAfterBurner": {"name": "native", "maxHeight": 10, "maxRadius": 0.3}}}
        # builtinPreset is populated by findAircraftBlk.
        from unittest.mock import patch
        with patch("util.glide.aircraftWeapons", return_value=weapons):
            self.assertEqual(len(aircraftGuns(skeleton, blk)), 2)
            lua = generateAircraftLua("wt_test", "test", "test.mdl", skeleton, blk,
                sounds={"guns": {"a.blk": ["gun0_0", "gun0_1"]}, "engine": {"idle": "idle", "full": "full", "wep": "wep"},
                        "gear": {"start": "gear_start", "loop": "gear_loop", "end": "gear_end"}})
        self.assertIn('ENT.WTHideCrew = false', lua)
        self.assertIn('"maxHeight":10', lua)
        self.assertNotIn('mesh.Begin( result, MATERIAL_TRIANGLES', lua)
        self.assertNotIn('volumeMesh:Draw()', lua)
        self.assertIn('include("wt_jet_exhaust/volume.lua")', lua)
        self.assertIn('AddCSLuaFile("wt_jet_exhaust/exhaust.lua")', lua)
        self.assertIn('draw_wt_volume(origin, angles, flame)', lua)
        self.assertNotIn('PLUME_V0', lua)
        self.assertIn('FireDelay = 0.03333', lua)
        self.assertIn('SingleShotSound = "wt_test.Gun0"', lua)
        self.assertNotIn('SingleShotSound = ""', lua)
        self.assertEqual(lua.count('SingleShotSound = '), 1)
        self.assertIn('wt/wt_test/gun0_1.wav', lua)
        self.assertIn('self:CreateLoopingSound("wt_idle"', lua)
        self.assertIn('90):PlayEx(0, 100)', lua)
        self.assertIn('wt/wt_test/gear_loop.wav', lua)
        self.assertIn('elseif self.wtGearMoving then', lua) # no lock sound on initial spawn
        self.assertIn('ent.wtGearMotor:Stop()', lua)
        self.assertNotIn('local opacity = 1 - math.exp(', lua)
        self.assertIn('VOLUME.preNominalEasingParams', lua)

    def test_aircraft_sound_uses_gun_event_not_generic_layer(self):
        import tempfile
        import json
        import numpy as np
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from util.glide import exportAircraftSounds
        ref = "gsh.blk"
        weapon = {"blk": ref, "trigger": "cannon", "weaponBlk": {"gunSound": {
            "pathStudio": "aircraft/weapon", "outside": "gsh_30_1_outside"}}}
        names = {b"gun": "gsh_30_1_close-001", b"extra": "20k_close-001", b"tail": "gsh_30_1_last_close-001"}
        bank = SimpleNamespace(instruments={g: SimpleNamespace(wave=g) for g in names},
            waves={g: g for g in names}, sample=lambda g: (names[g],), walk=lambda g: names,
            decode=lambda guids: None)
        renderer = SimpleNamespace(instrument=lambda guid: np.ones(100, np.float32) * 0.1)
        with tempfile.TemporaryDirectory() as temp, patch("util.glide.aircraftWeapons", return_value=[weapon]), \
             patch("util.glide.path.isfile", return_value=True), \
             patch("util.wtsound.readStrings", return_value={"event:/aircraft/weapon/gsh_30_1_outside": b"event"}), \
             patch("util.wtsound.SoundBank", return_value=bank), patch("util.wtsound.Renderer", return_value=renderer):
            sounds = exportAircraftSounds("unused", {}, temp)
            self.assertEqual(sounds["guns"][ref], ["gun0_0"])
            self.assertEqual(json.loads(Path(temp, "sources.json").read_text())[ref]["samples"], ["gsh_30_1_close-001"])
            self.assertTrue(Path(temp, "gun0_0.wav").is_file())

    def test_helicopter_sound_mapping_and_complete_fallback(self):
        import tempfile
        import json
        import numpy as np
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from util.glide import exportAircraftSounds, generateAircraftLua
        config = {"native_heli": {
            "engines": {"outside": {"path": "aircraft/engines", "eventFront": "", "eventBack_1": "turbine"}},
            "propellers": {"outside": {"path": "aircraft/engines", "event_1": "rotor", "event_2": "tail"}}}}
        refs = {"event:/aircraft/engines/" + n: n for n in ("turbine", "rotor", "tail")}
        bank = SimpleNamespace(events={n: SimpleNamespace(layouts=["rpm", "rpm2", "variant"]) for n in refs.values()},
            layouts={n: (n, []) for n in ("rpm", "rpm2", "variant")},
            params={"rpm": ("rpm", 30, 2200, 30), "rpm2": ("rpm2", 0, 2700, 0),
                    "variant": ("rpm_result_custom", 0, 100, 0)},
            walk=lambda g: [], decode=lambda gs: None)
        blk = {"Sound": {"Engine": "native_heli"}, "helicopter": {}, "fm": {}}
        with tempfile.TemporaryDirectory() as temp, patch("util.glide.path.isfile", return_value=True), \
             patch("util.glide.VROMFS", return_value=SimpleNamespace(readBlk=lambda p: config)), \
             patch("util.wtsound.readStrings", return_value=refs), \
             patch("util.wtsound.SoundBank", return_value=bank), \
             patch("util.wtsound.Renderer", return_value=SimpleNamespace(event=lambda *a: np.ones(100) * 0.1)) as render:
            sounds = exportAircraftSounds("unused", blk, temp)
            self.assertEqual(sounds["helicopter"], ["heli_0", "heli_1", "heli_2"])
            self.assertNotIn("engine", sounds)
            params = render.call_args.args[1]
            self.assertEqual((params["rpm"], params["rpm2"], params["broken"]), (2200, 2700, 0))
            self.assertEqual(params["rpm_result_custom"], 100)
            self.assertIn(b"cue ", Path(temp, "heli_0.wav").read_bytes())
            source = json.loads(Path(temp, "sources.json").read_text())["helicopter"]
            self.assertEqual(source[2]["event"], "event:/aircraft/engines/tail")
            # A missing rotor must not leave half a native engine layered over the defaults.
            refs.pop("event:/aircraft/engines/tail")
            self.assertNotIn("helicopter", exportAircraftSounds("unused", blk, temp))
        node = SimpleNamespace(name="root", wtm=[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
        skeleton = SimpleNamespace(getNodes=lambda: [node], getNodeByName=lambda n: None)
        lua = generateAircraftLua("wt_test", "test", "test.mdl", skeleton, blk, sounds=sounds)
        self.assertIn('ENT.RotorBeatInterval = 0', lua)
        self.assertIn('wt/wt_test/heli_2.wav', lua)
        self.assertIn('self:GetIsEngineDying()', lua)
        self.assertNotIn('"wt_idle"', lua)
        self.assertNotIn('BaseClass.OnUpdateSounds(self)', lua)
        fallback = generateAircraftLua("wt_test", "test", "test.mdl", skeleton, blk)
        self.assertNotIn('ENT.RotorBeatInterval = 0', fallback)
        self.assertNotIn('function ENT:OnUpdateSounds()', fallback)

    def test_aircraft_countermeasures_respect_wt_weapon_slots(self):
        from types import SimpleNamespace
        from util.glide import generateAircraftLua
        node = SimpleNamespace(name="root", wtm=[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
        skeleton = SimpleNamespace(getNodes=lambda: [node], getNodeByName=lambda n: node if n == "root" else None)
        ww2 = {"fm": {}, "WeaponSlots": {"WeaponSlot": [{"index": 0, "WeaponPreset": {"Weapon": [{"trigger": "bombs"}]}}]}}
        jet = {"fm": {}, "WeaponSlots": {"WeaponSlot": [{"index": 0, "WeaponPreset": {"Weapon": [{"trigger": "countermeasures", "bullets": 48}]}}]}}
        self.assertIn("ENT.CountermeasureCount = 0", generateAircraftLua("wt_p51", "p51", "models/p51.mdl", skeleton, ww2))
        self.assertNotIn("ENT.CountermeasureCount = 0", generateAircraftLua("wt_su33", "su33", "models/su33.mdl", skeleton, jet))

    def test_heli_cannon_prefix_does_not_select_generic_samples(self):
        import tempfile
        import numpy as np
        from types import SimpleNamespace
        from unittest.mock import patch
        from util.glide import exportAircraftSounds
        weapon = {"blk": "cannon.blk", "trigger": "cannon", "weaponBlk": {"gunSound": {
            "pathStudio": "aircraft/weapon", "outside": "cannon_gsh_30_2_outside"}}}
        names = {b"gun": "gsh_30_2_close-001", b"extra": "gsh_30_alt_close-001"}
        bank = SimpleNamespace(instruments={g: SimpleNamespace(wave=g) for g in names}, waves={g:g for g in names},
            sample=lambda g: (names[g],), walk=lambda g: names, decode=lambda gs: None)
        with tempfile.TemporaryDirectory() as temp, patch("util.glide.aircraftWeapons", return_value=[weapon]), \
             patch("util.glide.path.isfile", return_value=True), \
             patch("util.glide.VROMFS", return_value=SimpleNamespace(readBlk=lambda p: {})), \
             patch("util.wtsound.readStrings", return_value={"event:/aircraft/weapon/cannon_gsh_30_2_outside": b"event"}), \
             patch("util.wtsound.SoundBank", return_value=bank), \
             patch("util.wtsound.Renderer", return_value=SimpleNamespace(instrument=lambda g: np.ones(100) * 0.1)):
            sounds = exportAircraftSounds("unused", {}, temp)
            self.assertEqual(sounds["guns"]["cannon.blk"], ["gun0_0"])

    def test_gear_audio_resolves_config_event_and_exports_three_parts(self):
        import tempfile
        import numpy as np
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from util.glide import exportAircraftSounds
        names = {b"s": "chasis_start", b"l": "chasis_loop", b"e": "chasis_end"}
        bank = SimpleNamespace(instruments={g: SimpleNamespace(wave=g) for g in names},
            waves={g: g for g in names}, sample=lambda g: (names[g],), walk=lambda g: names,
            decode=lambda guids: None)
        config = {"misc_effects": {"path": "aircraft/effects", "eventChasis": "chasis"}}
        with tempfile.TemporaryDirectory() as temp, patch("util.glide.path.isfile", return_value=True), \
             patch("util.glide.VROMFS", return_value=SimpleNamespace(readBlk=lambda p: config)), \
             patch("util.wtsound.readStrings", return_value={"event:/aircraft/effects/chasis": b"event"}), \
             patch("util.wtsound.SoundBank", return_value=bank), \
             patch("util.wtsound.Renderer", return_value=SimpleNamespace(instrument=lambda g: np.ones(100) * 0.1)):
            sounds = exportAircraftSounds("unused", {"fm": {"GearActuatorSpeed": 0.2}}, temp)
            self.assertEqual(sounds["gear"], {"start": "gear_start", "loop": "gear_loop", "end": "gear_end"})
            self.assertIn(b"cue ", Path(temp, "gear_loop.wav").read_bytes())
            self.assertNotIn(b"cue ", Path(temp, "gear_start.wav").read_bytes())

    def test_aircraft_sounds_missing_bank_preserves_defaults(self):
        from util.glide import exportAircraftSounds
        self.assertEqual(exportAircraftSounds("Z:/absent", {}, "unused"), {})

    def test_native_heat_is_optional_and_has_no_water_fallback(self):
        from types import SimpleNamespace
        from util.glide import generateAircraftLua
        node = SimpleNamespace(name="root", wtm=[[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
        skeleton = SimpleNamespace(getNodes=lambda: [node], getNodeByName=lambda name: None)
        for texture in ("", "models/wt_glide/wt_test/exhaust"):
            lua = generateAircraftLua("wt_test", "test", "models/test.mdl", skeleton, {"fm": {}, "exhaustTexture": texture})
            self.assertNotIn("dev/water_normal", lua)
            self.assertNotIn('BuildVolume', lua)
            self.assertNotIn('volumeMesh', lua)
            if texture:
                self.assertIn('exhaust.Heat(', lua)
                self.assertIn('AddCSLuaFile("wt_jet_exhaust/volume.lua")', lua)
                self.assertIn('draw_wt_volume(origin, angles, flame)', lua)
            else:
                self.assertNotIn('include("wt_jet_exhaust/', lua)

    def test_flaperons_keep_nested_bones_but_drive_only_parent_hinges(self):
        import numpy as np
        from types import SimpleNamespace
        from util.glide import AIRCRAFT_BONE_RE, controlSurfaces
        root = SimpleNamespace(name='root', parent=None, wtm=np.eye(4))
        nodes = {}
        # Local Y hinge runs spanwise, not vertically in aircraft coordinates.
        hinge = np.array([[1, 0, 0, 0], [0, 0, -1, 0], [0, 1, 0, 0], [0, 0, 0, 1]])
        for side in ('l', 'r'):
            parent = SimpleNamespace(name='flaperon_' + side, parent=root, wtm=hinge)
            child = SimpleNamespace(name='flaperon1_' + side, parent=parent, wtm=hinge)
            nodes.update({n.name: n for n in (parent, child)})
        class Model(list):
            skeleton = SimpleNamespace(getNodeByName=nodes.get)
            def getVertex(self, index, *args):
                return [(-2, 0, 0), (-1, 0, 1), (-1, 0, -1)][index]
        model = Model(SimpleNamespace(name=name, skinned=False, faces=[(0, 1, 2)]) for name in nodes)
        self.assertTrue(all(AIRCRAFT_BONE_RE.fullmatch(name) for name in nodes))
        controls = controlSurfaces(model)
        self.assertEqual([c[0] for c in controls], ['flaperon_l', 'flaperon_r'])
        self.assertTrue(all(c[1] == 'GetAileron' for c in controls))
        self.assertEqual(controls[0][3], -controls[1][3])
        self.assertEqual(abs(controls[0][3]), 20)

    def test_gear_sequences_preserve_neutral_ailerons(self):
        import numpy as np
        from types import SimpleNamespace
        from util.glide import gearSequences
        root = SimpleNamespace(idx=0, name="root", parent=None, tm=np.eye(4), wtm=np.eye(4))
        wing = SimpleNamespace(idx=1, name="aileron_l", parent=root, tm=np.eye(4), wtm=np.eye(4))
        gear = SimpleNamespace(idx=2, name="gear_l", parent=root, tm=np.eye(4), wtm=np.eye(4))
        nodes = [root, wing, gear]
        skeleton = SimpleNamespace(getNodes=lambda: nodes, getReducedBones=lambda keep: (nodes, {}),
                                   getReducedSMD=lambda kept: "version 1\nnodes\nend\nskeleton\n")
        def sample(t):
            q = lambda x: (0, 0, 0, 1, x, 0, 0, 1, 1, 1)
            return {"aileron_l": q(t), "gear_l": q(t), "root": q(999)}
        sequences = gearSequences(skeleton, set(), SimpleNamespace(duration=2, sample=sample), {"GearActuatorSpeed": 0.2})
        self.assertIn("time 150\n", sequences["move_gear_down"])
        self.assertNotIn("time 151\n", sequences["move_gear_down"])
        for sequence in sequences.values():
            wing_lines = [line for line in sequence.splitlines() if line.startswith("1 ")]
            self.assertTrue(wing_lines)
            self.assertTrue(all(float(line.split()[1]) == 40 for line in wing_lines))
            self.assertNotIn("39960.0000", sequence) # unrelated animation channels must not move the root
        self.assertIn("2 80.0000", sequences["gear_down"])
        self.assertIn("2 0.0000", sequences["gear_up"])
        self.assertIn("2 0.0000", sequences["idle"])

    def test_gear_pose_bakes_into_rotation_free_bones(self):
        import numpy as np
        from math import cos, sin, radians
        from util.glide import poseSMD, poseWorld, AIRCRAFT_GEAR_RE

        class Node:
            def __init__(self, idx, name, parent, tm):
                self.idx, self.name, self.parent, self.tm = idx, name, parent, tm
                self.wtm = (np.array(parent.wtm) @ np.array(tm) if parent else np.array(tm)).tolist()
        def tm(p, deg = 0.0):
            c, s = cos(radians(deg)), sin(radians(deg))
            return [[c, -s, 0, p[0]], [s, c, 0, p[1]], [0, 0, 1, p[2]], [0, 0, 0, 1]]
        root = Node(0, "root", None, tm((0, 0, 0)))
        gear = Node(1, "gear_l", root, tm((1, 0, 2), 30)) # rotated frame, like Dagor nodes
        wheel = Node(2, "wheel_l", gear, tm((0, -1, 0)))
        class Skeleton:
            def getNodes(self): return [root, gear, wheel]
        # the a2d swings the strut 90 degrees about its local z
        q = (0.0, 0.0, sin(radians(45)), cos(radians(45)), 1.0, 0.0, 2.0, 1.0, 1.0, 1.0)
        world = poseWorld(Skeleton(), {"gear_l": q}, AIRCRAFT_GEAR_RE)
        lines = poseSMD(Skeleton(), [root, gear, wheel], world)
        # composing the SMD frames (R = Rz Ry Rx) puts every bone where the animated node is, z mirrored
        def mat(v):
            rx, ry, rz = v[3:]
            Rx = np.array([[1, 0, 0], [0, cos(rx), -sin(rx)], [0, sin(rx), cos(rx)]])
            Ry = np.array([[cos(ry), 0, sin(ry)], [0, 1, 0], [-sin(ry), 0, cos(ry)]])
            Rz = np.array([[cos(rz), -sin(rz), 0], [sin(rz), cos(rz), 0], [0, 0, 1]])
            m = np.eye(4)
            m[:3, :3], m[:3, 3] = Rz @ Ry @ Rx, v[:3]
            return m
        composed = np.eye(4)
        for k, line in enumerate(lines):
            composed = composed @ mat([float(v) for v in line.split()[1:]])
            self.assertTrue(np.allclose(composed[:3, 3], np.array(world[k])[:3, 3] * [40, 40, -40], atol = 1e-3))
        self.assertTrue(np.allclose(np.array(world[1])[:3, 3], [1, 0, 2])) # swing pivots in place

    def test_hidden_and_collision_nodes(self):
        from util.glide import aircraftCollisionNodes, aircraftHiddenNodes
        blk = {"WeaponSlots": {"HideNodes": {"node": ["pylon1", "fuse4"]}, "WeaponSlot": [{"index": 0, "WeaponPreset": [{"ShowNodes": {"node": "fuse4"}}]}]}}
        names = ["fuse", "fuse4", "pylon1", "flare3", "prop01_1", "prop02_1", "prop01_1_dmg", "jet_flame", "chute1", "chute2", "chute3"]
        self.assertEqual(aircraftHiddenNodes(names, blk), {"pylon1", "flare3", "prop02_1", "prop01_1_dmg"}) # jet_flame stays, scaled with thrust
        self.assertEqual(aircraftCollisionNodes(["fuse_dm", "wing1_l_dm", "tank3_dm", "gear_l_dm", "wingcontrol_dm"]), {"fuse_dm", "wing1_l_dm"})
        from util.wtloadout import hiddenNodes
        self.assertFalse(hiddenNodes({}, [], ["chute1", "chute2", "chute3"]))
        self.assertEqual(hiddenNodes({"WeaponSlots": {"HideNodes": {"node": "chute1"}}}, [], ["chute1"]), {"chute1"})

    def test_remove_objects_prunes_unused_materials(self):
        from types import SimpleNamespace
        mdl = Model("plane", materials=(SimpleNamespace(getName=lambda: "body_mat"), SimpleNamespace(getName=lambda: "prop_mat")))
        body = mdl.newObject("fuse")
        body.appendMaterial("body_mat")
        prop = mdl.newObject("prop02_1")
        prop.appendMaterial("prop_mat")
        mdl.removeObjects({"prop02_1"})
        self.assertEqual([m.getName() for m in mdl.materials], ["body_mat"])

    def test_find_aircraft_blk_matches_hyphenated_and_model_field(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from util.glide import findAircraftBlk, defaultOptions
        files = {
            "config/gameplay.blk": {},
            "gamedata/flightmodels/bf-109a_1.blk": {"model": "bf_109a_1"},
            "gamedata/flightmodels/fm/bf-109a_1.blk": {"Mass": {"EmptyMass": 1900.0, "MaxFuelMass0": 177.0}},
            "gamedata/flightmodels/ef_2000a.blk": {"model": "f_2000a", "fmFile": "fm/f_2000a.blk"},
            "gamedata/flightmodels/fm/f_2000a.blk": {"Mass": {"EmptyMass": 11000.0, "MaxFuelMass0": 4000.0}},
        }
        vfs = SimpleNamespace(files=set(files), readBlk=lambda k: dict(files[k]))
        with patch("util.glide.findGameRoot", return_value="root"), patch("util.glide.VROMFS", return_value=vfs):
            bf = findAircraftBlk("root/res/aircrafts/germ_bf_109.grp", "bf_109a_1")
            ef = findAircraftBlk("root/res/aircrafts/air.grp", "f_2000a")
        self.assertEqual(bf["fm"]["Mass"]["EmptyMass"], 1900.0)
        self.assertEqual(ef["fm"]["Mass"]["EmptyMass"], 11000.0)
        self.assertEqual(defaultOptions(bf), {"aircraft": True, "helicopter": False, "mass": 2077.0, "maxSpeed": 2400.0, "engineForce": 350.0})


class TankSmokeTest(unittest.TestCase):
    def test_tank_smoke_weapon_filters_barrels_and_finds_ejection_launchers(self):
        from types import SimpleNamespace
        from util.glide import tankSmokeWeapon, findTankSmoke
        barrel = {
            "triggerGroup": "smoke",
            "emitter": "emtr_smoke_01",
            "weaponBlk": {"mesh": "t55_smoke_barrel", "rocket": {"bulletType": "smoke_grenade_tank", "startSpeed": 1.0}},
        }
        grenade = {
            "triggerGroup": "smoke",
            "emitterGenRange": (1, 2),
            "emitterGenFmt": "emtr_mortar_flame_%02d",
            "salvo": 2,
            "salvoDelay": 0.5,
            "weaponBlk": {
                "mesh": "grenade_cn_76mm",
                "reloadTime": 8.0,
                "rocket": {"bulletType": "smoke_grenade_tank", "startSpeed": 16.0, "endSpeed": 16.0,
                           "maxDistance": 12.0, "explosionEffect": "smoke_shell_explosion",
                           "smokeActivateTime": 2.0, "smokeTime": 20.0, "smokeShellRad": 9.0},
            },
        }
        blk = {
            "commonWeapons": {"Weapon": [barrel]},
            "modifications": {"tank_smoke_screen_system_mod": {"effects": {"commonWeapons": {"Weapon": [grenade]}}}},
        }
        self.assertIsNone(tankSmokeWeapon(blk, upgraded=False))
        self.assertIs(tankSmokeWeapon(blk, upgraded=True), grenade)

        class Node:
            def __init__(self, idx, name, parent, pos, xAxis=(1.0, 0.0, 0.0)):
                self.idx, self.name, self.parent = idx, name, parent
                self.wtm = [[xAxis[0], 0, 0, pos[0]], [xAxis[1], 1, 0, pos[1]], [xAxis[2], 0, 1, pos[2]], [0, 0, 0, 1]]

        root = Node(0, "", None, (0, 0, 0))
        turret = Node(1, "bone_turret", root, (0.2, 1.5, 0.0))
        mount = Node(2, "bone_grenade", turret, (0.2, 1.5, 0.0))
        e1 = Node(3, "emtr_mortar_flame_01", mount, (0.2, 1.8, -1.5), (0.8, 0.6, 0.0))
        e2 = Node(4, "emtr_mortar_flame_02", mount, (0.2, 1.8, 1.5), (0.8, 0.6, 0.0))
        nodes = [root, turret, mount, e1, e2]
        skeleton = SimpleNamespace(getNodes=lambda: nodes, getNodeByName=lambda n: next((x for x in nodes if x.name == n), None))
        smoke = findTankSmoke(blk, skeleton)
        self.assertEqual(smoke["mesh"], "grenade_cn_76mm")
        self.assertEqual(len(smoke["emitters"]), 2)
        self.assertTrue(all(e["turret"] and e["bone"] == "bone_turret" for e in smoke["emitters"]))
        self.assertAlmostEqual(smoke["emitters"][0]["pos"][2], 12.0)
        self.assertAlmostEqual(smoke["speed"], 640.0)
        self.assertAlmostEqual(smoke["smokeRadius"], 360.0)
        self.assertTrue(smoke["airburst"])
        self.assertAlmostEqual(smoke["burstTime"], 0.75, places=2)
        self.assertAlmostEqual(smoke["burstDistance"], 480.0, places=1)

    def test_compile_smoke_models_and_generate_lua(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from util.glide import compileSmokeModels, generateLua

        class Node:
            def __init__(self, idx, name, parent, pos):
                self.idx, self.name, self.parent = idx, name, parent
                self.wtm = [[1, 0, 0, pos[0]], [0, 1, 0, pos[1]], [0, 0, 1, pos[2]], [0, 0, 0, 1]]

        root = Node(0, "", None, (0, 0, 0))
        turret = Node(1, "bone_turret", root, (0, 1, 0))
        emtr1 = Node(2, "emtr_mortar_flame_01", turret, (1, 2, 0.5))
        emtr2 = Node(3, "emtr_mortar_flame_02", turret, (1, 2, -0.5))
        nodes = [root, turret, emtr1, emtr2]

        class Skeleton:
            def getNodes(self): return nodes
            def getNodeByName(self, name): return next((n for n in nodes if n.name == name), None)
            def getReducedBones(self, keep):
                kept = [n for n in nodes if n.idx == 0 or n.name in keep]
                bmap = {n.idx: (kept.index(n) if n in kept else 0) for n in nodes}
                return kept, bmap
            def getReducedSMD(self, kept):
                return "nodes\n" + "\n".join(f'{i} "{n.name or "_ROOT"}" {0 if i else -1}' for i, n in enumerate(kept)) + "\nend\nskeleton\ntime 0\n0 0 0 0 0 0 0\nend"

        class Mat:
            def __init__(self, name): self._name = name
            def getName(self): return self._name
            def setName(self, name): self._name = name

        grenade = Model("grenade_cn_76mm", materials=(Mat("grenade_mat"),))
        gObj = grenade.newObject("@root")
        gObj.appendMaterial("grenade_mat")
        grenade.appendVerts([(0, 0, 0), (0.2, 0, 0), (0, 0.1, 0)], [(0, 0), (1, 0), (0, 1)], scale=False)
        gObj.appendFace((0, 1, 2))

        smoke = {
            "mesh": "grenade_cn_76mm",
            "grenadeModel": grenade,
            "matMap": {"grenade_mat": "smoke_grenade_mat"},
            "emitters": [
                {"name": "emtr_mortar_flame_01", "bone": "bone_turret", "turret": True, "pos": [40.0, 20.0, 40.0], "dir": (0.8, 0.0, 0.6)},
                {"name": "emtr_mortar_flame_02", "bone": "bone_turret", "turret": True, "pos": [40.0, -20.0, 40.0], "dir": (0.8, 0.0, 0.6)},
            ],
            "salvo": 2,
            "salvoDelay": 0.5,
            "reloadTime": 8.0,
            "speed": 640.0,
            "activateTime": 2.0,
            "smokeTime": 20.0,
            "smokeRadius": 360.0,
        }

        with tempfile.TemporaryDirectory() as d:
            qc = Path(d) / "ztz_99a.qc"
            qc.write_text('$modelname "wt_glide/ztz_99a.mdl"\n$cdmaterials "models/wt_glide/ztz_99a"\n')
            targets = compileSmokeModels(qc, Skeleton(), smoke)
            self.assertEqual([name for _, name in targets], ["ztz_99a_smoke", "ztz_99a_smoke_rack"])
            self.assertEqual(smoke["projModel"], "models/wt_glide/ztz_99a_smoke.mdl")
            self.assertEqual(smoke["rackModel"], "models/wt_glide/ztz_99a_smoke_rack.mdl")
            self.assertEqual(smoke["bodygroups"], [(0, 1), (1, 2)])
            rackQcText = (Path(d) / "ztz_99a_smoke_rack.qc").read_text()
            self.assertIn('$bodygroup "smoke_00"', rackQcText)
            self.assertIn('$bodygroup "smoke_01"', rackQcText)
            self.assertIn("smoke_grenade_mat", (Path(d) / "ztz_99a_smoke.smd").read_text())
            self.assertIn("smoke_grenade_mat", (Path(d) / "ztz_99a_smoke_rack_00.smd").read_text())

        lua = generateLua("wt_ztz_99a", "ZTZ-99A", "models/wt_glide/ztz_99a.mdl", Skeleton(), None, smoke=smoke)
        self.assertIn('name = "Smoke Grenades"', lua)
        self.assertIn("self.wtSmokeRack = ClientsideModel(SMOKE.rackModel", lua)
        self.assertNotIn("EF_BONEMERGE", lua)
        self.assertIn('self.wtSmokeRackTurretBone = self.wtSmokeRack:LookupBone("bone_turret")', lua)
        self.assertIn("self.wtSmokeRack:ManipulateBoneAngles(self.wtSmokeRackTurretBone", lua)
        self.assertIn("FireSmoke", lua)
        self.assertIn("DetonateSmokeGrenade", lua)
        self.assertIn("SpawnAirburstBloom", lua)
        self.assertIn('net.Receive("WTGlide.SmokeBurst"', lua)
        self.assertIn('self:SetNW2Int("WTSmokeFired", 0)', lua)
        self.assertIn("self.wtSmokeRack:Remove()", lua)
        self.assertIn('weapon.CrosshairImage = ""', lua)
        self.assertIn("function ENT:WeaponThink(self_tbl)", lua)
        self.assertIn("if not full_update and IsValid(self.wtSmokeRack) then", lua)
        self.assertIn('hook.Add("Think", "WTGlide.SmokeCurtainThink"', lua)
        self.assertNotIn("timer.Create", lua)
        self.assertNotIn("timer.Simple", lua)

        plainLua = generateLua("wt_plain", "Plain", "models/wt_glide/plain.mdl", Skeleton(), None)
        self.assertNotIn("function ENT:OnActivateWeapon", plainLua)
        self.assertNotIn("function ENT:WeaponThink", plainLua)
        self.assertIn("phys:SetInertia(", plainLua)
        # SwitchGear must early-return before Clamp(index, self.minGear, self.maxGear)
        # because Glide's UpdateGearList() calls SwitchGear(0, 0) before self.minGear/maxGear exist.
        sw_start = plainLua.index("function ENT:SwitchGear(index, cooldown)")
        sw_body = plainLua[sw_start:sw_start + 450]
        self.assertLess(sw_body.index("if prev == index then return end"), sw_body.index("Clamp(index, self.minGear, self.maxGear)"))
        self.assertIn("if self.minGear and self.maxGear then", sw_body)
        self.assertNotIn('NetworkVar("Float", "WTRecoilTime")', plainLua)
        self.assertIn('SetNW2Float("WTRecoilTime"', plainLua)

    def test_multi_shell_reload_switch_projectile_trail_and_roof_mg_orbit(self):
        from types import SimpleNamespace
        from util.glide import tankAmmoTypes, generateLua, resolveBulletIcon

        def node(name, x, y, z):
            wtm = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [x, y, z, 1]]
            return SimpleNamespace(name=name, wtm=wtm, parent=None, children=[])

        class Skeleton:
            def __init__(self):
                self._nodes = [
                    node("bone_turret", -0.6, 2.3, 0.0),
                    node("bone_gun", -0.2, 2.6, 0.0),
                    node("bone_gun_barrel", 1.1, 2.6, 0.0),
                    node("emtr_gun_flame_01", 2.8, 2.6, 0.0),
                    node("bone_mg_aa_h", 0.09, 3.22, -0.13),
                    node("bone_mg_aa_v", -0.33, 3.40, -0.13),
                    node("emtr_mg_flame_01", 0.38, 3.45, -0.13),
                    node("bone_wheel_l_01", 1.5, 0.5, 1.0),
                    node("bone_wheel_r_01", 1.5, 0.5, -1.0),
                    node("bone_wheel_l_02", -1.5, 0.5, 1.0),
                    node("bone_wheel_r_02", -1.5, 0.5, -1.0),
                ]
            def getNodes(self): return self._nodes
            def getNodeByName(self, n): return next((x for x in self._nodes if x.name == n), None)

        blk = {
            "commonWeapons": {
                "Weapon": [
                    {
                        "trigger": "gunner0",
                        "emitter": "emtr_gun_flame_01",
                        "weaponBlk": {
                            "shotFreq": 3.334,
                            "bulletsCartridge": 70,
                            "reloadTime": 10.0,
                            "bullet": {"bulletName": "30mm_mk320", "bulletType": "apds_autocannon", "caliber": 0.03, "speed": 1480.0},
                            "30mm_173_APDS_FS": {"bullet": {"bulletName": "30mm_mk258", "bulletType": "apds_fs_long_tank", "caliber": 0.03, "speed": 1430.0}},
                            "30mm_173_HEI": {"bullet": {"bulletName": "30mm_mk_266", "bulletType": "he_i_t", "caliber": 0.03, "speed": 1080.0, "explosiveMass": 0.032}},
                        },
                    },
                    {
                        "trigger": "gunner2",
                        "triggerGroup": "machinegun",
                        "emitter": "emtr_mg_flame_01",
                        "turret": {"head": "bone_mg_aa_h", "gun": "bone_mg_aa_v"},
                        "weaponBlk": {"shotFreq": 10.0, "bullets": 200},
                    },
                ]
            },
            "modifications": {"30mm_173_APDS_FS": {}, "30mm_173_HEI": {}},
        }

        shells = tankAmmoTypes(blk, upgraded=True)
        self.assertEqual([s["name"] for s in shells], ["MK258 (APDS-FS)", "MK266 (HEI-T)"])
        self.assertTrue(shells[0]["isKinetic"])
        self.assertFalse(shells[1]["isKinetic"])
        self.assertEqual(resolveBulletIcon({"bulletType": "apds_fs_long_tank"}), "apdsfs_tank")
        self.assertEqual(resolveBulletIcon({"bulletType": "he_i_t"}), "he_frag_tank")

        lua = generateLua(
            "wt_cm_34", "CM34", "models/wt_glide/cm_34.mdl", Skeleton(), blk,
            sounds={"reload": ("reload", 6.0)},
        )
        # Multi-shell table, native Glide icons (no WT HUD icons), and reload-on-switch
        self.assertIn("local WT_SHELLS = {", lua)
        self.assertIn('Name = "MK258 (APDS-FS)"', lua)
        self.assertIn('Name = "MK266 (HEI-T)"', lua)
        self.assertIn('icon = "glide/icons/rocket.png"', lua)
        self.assertNotIn("wt_icons/", lua)
        self.assertNotIn("function ENT:SelectWeaponIndex", lua)
        self.assertIn("local loaded_idx = self.wtLoadedShell or shell_idx", lua)
        self.assertIn("local switched_shell = loaded_idx ~= shell_idx", lua)
        self.assertIn("local shell = WT_SHELLS[loaded_idx] or WT_SHELL", lua)
        self.assertIn("self.wtLoadedShell = shell_idx", lua)
        self.assertIn("weapon.ammo = 1", lua)
        self.assertIn("other.nextFire = Max(other.nextFire or 0, ready_at)", lua)
        # Cannon smoke trail patches glide_projectile prototype Think and prevents tick-0 / backward clipping
        self.assertIn("ENT.WTGlideTank = true", lua)
        self.assertIn('scripted_ents.GetStored("glide_projectile")', lua)
        self.assertIn("WTGlide.ProjectileTrail", lua)
        self.assertIn('SetNW2Vector("WTMuzzlePos", projectile_pos)', lua)
        self.assertIn("eff:SetOrigin(projectile_pos + dir * (16 + shell.MuzzleScale * 14))", lua)
        # Roof MG exact kinematic orbit (yaw offset + pitch offset rotated by mg yaw)
        self.assertIn("self.mgYawOffset =", lua)
        self.assertIn("self.mgPitchOffset =", lua)
        self.assertIn("mg_yaw_ang[2] = mg:GetLastBodyAngle()[2]", lua)
        self.assertIn("mg_pitch_pos:Rotate(mg_yaw_ang)", lua)

    def test_vtf_helper_and_game_dir_helpers(self):
        import tempfile
        from unittest.mock import patch
        from util.vtf import buildVtfCmdArgs, detectVtfCmd
        from util.enums import TEXTURE_GENERIC, TEXTURE_MASKED, TEXTURE_NORMAL, VTF_FORMAT_BC7, VTF_FORMAT_DXT5
        from util.misc import isWarThunderDir, defaultMountSubdir, findWarThunderRootFromPath

        # Explicit configured path is preserved for downstream validation
        self.assertEqual(detectVtfCmd("C:/custom/bad_dir"), "C:/custom/bad_dir")

        # ficool2 VTFLib++ flags vs legacy flags
        with patch("util.vtf.isFicoolVtfCmd", return_value=True):
            args_bc7 = buildVtfCmdArgs("VTFCmd.exe", "a.dds", "out", VTF_FORMAT_BC7, TEXTURE_GENERIC)
            self.assertIn("-version", args_bc7)
            self.assertIn("7.5", args_bc7)
            self.assertIn("BC7", args_bc7)
            self.assertIn("-srgb", args_bc7)
            self.assertIn("-mfilter", args_bc7)
            args_norm = buildVtfCmdArgs("VTFCmd.exe", "n.dds", "out", VTF_FORMAT_DXT5, TEXTURE_NORMAL)
            self.assertIn("-normal", args_norm)
            self.assertIn("NORMAL", args_norm)
            self.assertNotIn("-srgb", args_norm)
            args_mask = buildVtfCmdArgs("VTFCmd.exe", "m.dds", "out", VTF_FORMAT_DXT5, TEXTURE_MASKED)
            self.assertIn("-dilate", args_mask)
            args_ui = buildVtfCmdArgs("VTFCmd.exe", "i.png", "out", uiIcon=True)
            self.assertIn("BGRA8888", args_ui)
            self.assertIn("-nomipmaps", args_ui)
            self.assertIn("CLAMPS", args_ui)

        with patch("util.vtf.isFicoolVtfCmd", return_value=False):
            args_legacy = buildVtfCmdArgs("VTFcmd.exe", "a.dds", "out", VTF_FORMAT_BC7, TEXTURE_GENERIC)
            self.assertNotIn("BC7", args_legacy)
            self.assertIn("DXT5", args_legacy)
            self.assertNotIn("-srgb", args_legacy)

        with tempfile.TemporaryDirectory() as d:
            wtRoot = Path(d) / "War Thunder"
            tanksDir = wtRoot / "content" / "base" / "res" / "tanks"
            tanksDir.mkdir(parents=True)
            (wtRoot / "aces.vromfs.bin").write_bytes(b"VRFs")
            self.assertTrue(isWarThunderDir(str(wtRoot)))
            self.assertEqual(defaultMountSubdir(str(wtRoot)), str(wtRoot / "content" / "base" / "res"))
            self.assertEqual(findWarThunderRootFromPath(str(tanksDir)), str(wtRoot))

    def test_generated_lua_strict_gmod_style_all_generators(self):
        import re
        from types import SimpleNamespace
        from util.glide import generateLua, generateAircraftLua

        def make_node(name, pos):
            return SimpleNamespace(
                name=name,
                wtm=[[1, 0, 0, pos[0]], [0, 1, 0, pos[2]], [0, 0, 1, pos[1]], [0, 0, 0, 1]],
                tm=[[1, 0, 0, pos[0]], [0, 1, 0, pos[2]], [0, 0, 1, pos[1]], [0, 0, 0, 1]],
                parent=None,
                children=[],
            )

        tank_nodes = [
            make_node("bone_turret", (0, 0, 2)),
            make_node("bone_gun", (0.5, 0, 2.1)),
            make_node("bone_gun_barrel", (1.2, 0, 2.1)),
            make_node("emtr_gun_flame", (3.0, 0, 2.1)),
            make_node("bone_wheel_l_01", (2, -1.5, 0.4)),
            make_node("bone_wheel_l_02", (-2, -1.5, 0.4)),
            make_node("bone_wheel_r_01", (2, 1.5, 0.4)),
            make_node("bone_wheel_r_02", (-2, 1.5, 0.4)),
        ]
        tank_skel = SimpleNamespace(
            getNodes=lambda: tank_nodes,
            getNodeByName=lambda n: next((x for x in tank_nodes if x.name == n), None),
        )
        tank_blk = {
            "commonWeapons": {
                "Weapon": {
                    "trigger": "gunner0",
                    "emitter": "emtr_gun_flame",
                    "weaponBlk": {
                        "shotFreq": 0.15,
                        "bullet": {"caliber": 0.125, "speed": 1700, "mass": 5.0, "bulletType": "apds_fs_long_tank"},
                        "125mm_he": {"bullet": {"caliber": 0.125, "speed": 850, "mass": 23.0, "explosiveMass": 3.4, "bulletType": "he_frag_fs_tank"}},
                    },
                }
            }
        }
        tank_lua = generateLua("wt_test_tank", "Test Tank", "models/wt_glide/test_tank.mdl", tank_skel, tank_blk)

        air_nodes = [make_node("pilot1", (2, 0, 0)), make_node("jet_flame1", (-4, 0, 0))]
        air_skel = SimpleNamespace(
            getNodes=lambda: air_nodes,
            getNodeByName=lambda n: next((x for x in air_nodes if x.name == n), None),
        )
        plane_lua = generateAircraftLua("wt_test_jet", "Test Jet", "models/wt_glide/test_jet.mdl", air_skel, {"fm": {"Length": 15.0}})
        heli_lua = generateAircraftLua("wt_test_heli", "Test Heli", "models/wt_glide/test_heli.mdl", air_skel, {"fm": {"Length": 15.0}, "helicopter": {}})

        for label, code in (("tank", tank_lua), ("plane", plane_lua), ("heli", heli_lua)):
            lines = code.splitlines()
            blank_run = 0
            for idx, line in enumerate(lines, 1):
                self.assertNotIn("\t", line, f"{label} L{idx} tab")
                self.assertEqual(line, line.rstrip(), f"{label} L{idx} trailing space")
                if line.strip() == "":
                    blank_run += 1
                    self.assertLessEqual(blank_run, 2, f"{label} L{idx} >2 consecutive blanks")
                    continue
                blank_run = 0
                stripped = re.sub(r'"(?:\\.|[^"\\])*"', '""', line)
                stripped = re.sub(r'\[=*\[.*?\]=*\]', '""', stripped)
                code_part = stripped.split("--", 1)[0]
                self.assertIsNone(re.search(r"!=|&&|\|\|", code_part), f"{label} L{idx} C-op: {line}")
                self.assertIsNone(re.search(r"\btimer\.(Simple|Create)\b", code_part), f"{label} L{idx} timer: {line}")
                self.assertIsNone(re.search(r"\(\s+|\s+\)|\[\s+|\s+\]|\{\s+|\s+\}", code_part.strip()), f"{label} L{idx} inner bracket space: {line}")
                if re.match(r"^\s*return\b", code_part) and idx > 1:
                    prev = lines[idx - 2].strip()
                    if prev:
                        self.assertRegex(prev, r"\b(then|do|else)\s*$|^function\b|^local function\b|^--", f"{label} L{idx} missing blank line before return")


