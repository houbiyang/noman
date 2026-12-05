using System;
using System.Linq;
using System.Reflection;
using UnityEngine;

namespace Qiongtu.Sandbox.Editor
{
    /// <summary>使用真实共享配置验证据点显示和新旧计分边界，不重建底图。</summary>
    public static class SandboxCaptureChecks
    {
        public static void Run()
        {
            var map = SandboxMapFactory.LoadDefinition();
            var layout = SandboxCaptureLayout.Load(map);
            float[] xs = { 4500, 4500, 7600, 7600, 6162.963f }, zs = { 8500, 4400, 8500, 4400, 5800 };
            for (int i = 0; i < 5; i++)
            {
                var p = layout.points[i];
                Check(p.id == "P-0" + (i + 1) && Mathf.Abs(p.x - xs[i]) < .01f && p.z == zs[i], "approved coordinate " + p.id);
                var boundary = SandboxCaptureLayout.Boundary(map, p);
                Check(boundary.Length >= 5 && boundary[0] == boundary[boundary.Length - 1], "closed effective boundary " + p.id);
                if (p.support == "bridge_deck")
                {
                    Check(boundary.All(v => v.z >= 5783.999f && v.z <= 5816.001f && Mathf.Abs(v.y - 28) < .001f), "bridge width/elevation, not riverbed");
                    Check(boundary.All(v => (new Vector2(v.x - p.x, v.z - p.z)).sqrMagnitude <= 250 * 250 + 1), "bridge circle intersection");
                    var bridge = map.roads.Single(road => road.id == p.bridgeRoadId);
                    var center = new Vector3(p.x, bridge.surfaceHeight, p.z);
                    var direction = new Vector3(0, -1, 1).normalized;
                    var bridgeClick = new Ray(center - direction * 100, direction);
                    Check(SandboxWorld.TryBridgeDeckHit(bridgeClick, out Vector3 hit)
                        && Vector3.Distance(hit, center) < .01f, "斜视桥面中心点击使用桥面坐标");
                    var riverClick = new Ray(bridgeClick.origin + Vector3.forward * (bridge.width / 2 + 1), direction);
                    Check(!SandboxWorld.TryBridgeDeckHit(riverClick, out _), "桥外水面点击不吸附到桥面");
                }
            }
            var input = new SandboxVictoryEvidence { mode = "qinglan_control", ruleVersion = SandboxBattleRules.CurrentProjectVersion,
                elapsedMinutes = 60, stages = Enumerable.Range(1, 3).Select(i => new SandboxGoalStage { stage = i, confirmed = true,
                    redGoals = 5, blueGoals = 0, evidence = "five points frozen fixture", objectives = layout.points.Select(p => new SandboxControlObjective {
                        point_id = p.id, name = p.name, owner = "red", redUnits = 1, blueUnits = 0 }).ToArray() }).ToArray() };
            var result = SandboxBattleRules.Evaluate(input);
            Check(result.final && result.redPoints == 30 && result.scoreMaximum == 30 && result.redScore100 == 100, "five-point scoring maximum");
            Check(SandboxBattleRules.Evaluate(SandboxBattleRules.ProjectPreview()).scoreMaximum == 18, "legacy replay unchanged");
            var sample = typeof(SandboxUnitView).GetMethod("SamplePointGameTrace", BindingFlags.NonPublic | BindingFlags.Static);
            var moving = new SandboxPointActor { trace = new[] {
                new SandboxPointLeg { x = 10, seconds = 2 },
                new SandboxPointLeg { x = 10, z = 30, seconds = 8 }
            } };
            Check((Vector2)sample.Invoke(null, new object[] { moving, 4f }) == new Vector2(10, 10),
                "地面动画保持服务端路段的时间与转角");
            Debug.Log("[穹图] 五据点同源配置、桥面裁切及新旧计分检查通过；hash=" + SandboxCaptureLayout.ContentHash);
        }

        /// <summary>通过实际场景投影检查切换到十秒结算后，模型能沿轨迹转弯并在重复刷新时保持进度。</summary>
        public static void RunMovementPlayback()
        {
            var root = new GameObject("移动回放验证");
            try
            {
                var world = root.AddComponent<SandboxWorld>();
                world.Initialize();
                var current = new SandboxServerView {
                    role = "host", context = new SandboxServerContext { branch_id = "test" },
                    game = new SandboxServerGame(), clock = new SandboxServerClock(),
                    decisions = new SandboxServerDecisions(), tasks = Array.Empty<SandboxServerTask>(),
                    timeline = Array.Empty<SandboxServerRecord>(), fivepoint = new SandboxFivepointView { step = 36, second = 180 },
                    units = new[] { new SandboxServerUnit { unit_id = "test", unit_type = "ground", side = "red",
                        position = new SandboxServerPosition { x = "50", y = "40" } } }
                };
                var next = JsonUtility.FromJson<SandboxServerView>(JsonUtility.ToJson(current));
                next.fivepoint = new SandboxFivepointView { step = 38, second = 190, settlement_seconds = 10, settlement_origin_step = 36 };
                next.units[0].position.x = "51";
                next.units[0].position.y = "41";
                Vector3 start = SandboxWorld.ArmyPosition(50, 40, SandboxUnitType.Ground);
                Vector3 end = SandboxWorld.ArmyPosition(51, 41, SandboxUnitType.Ground);
                next.movement_paths = new[] { new SandboxServerMovementPath { unit_id = "test", offsets = new[] { 0f, 2f, 10f },
                    points = new[] { new SandboxServerMovementPoint { x = start.x, z = start.z },
                        new SandboxServerMovementPoint { x = end.x, z = start.z }, new SandboxServerMovementPoint { x = end.x, z = end.z } } } };
                var projection = SandboxServerProjection.Convert(current);
                world.ApplyProjection(projection, true, serverUnits: current.units, serverView: current, upcomingFrame: next);
                var model = world.FindUnit("test").GetComponent<SandboxUnitView>();
                var clock = typeof(SandboxUnitView).GetField("pointActorSampledAt", BindingFlags.NonPublic | BindingFlags.Instance);
                var update = typeof(SandboxUnitView).GetMethod("Update", BindingFlags.NonPublic | BindingFlags.Instance);
                void CheckPosition(float seconds, float expectedX, float expectedZ)
                {
                    clock.SetValue(model, Time.realtimeSinceStartupAsDouble - seconds);
                    update.Invoke(model, null);
                    Vector3 position = model.transform.position;
                    Check(Mathf.Abs(position.x - expectedX) < .2f && Mathf.Abs(position.z - expectedZ) < .2f,
                        $"第 {seconds} 秒模型实际位置 {position}，预期 ({expectedX}, {expectedZ})");
                }
                CheckPosition(1, (start.x + end.x) / 2, start.z);
                CheckPosition(2, end.x, start.z);
                CheckPosition(6, end.x, (start.z + end.z) / 2);
                double sampledAt = (double)clock.GetValue(model);
                world.ApplyProjection(projection, true, serverUnits: current.units, serverView: current, upcomingFrame: next);
                Check((double)clock.GetValue(model) == sampledAt, "重复投影时保持移动进度");
                CheckPosition(10, end.x, end.z);
                Debug.Log("[穹图] 十秒回放的中途位置、转角、重复刷新和终点验证通过");
            }
            finally { UnityEngine.Object.DestroyImmediate(root); }
        }

        private static void Check(bool value, string message)
        {
            if (!value) throw new InvalidOperationException("五据点检查失败：" + message);
        }
    }
}
