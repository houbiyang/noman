using System;
using System.Linq;
using System.Reflection;
using UnityEditor;
using UnityEngine;
using UnityEngine.UIElements;

namespace Qiongtu.Sandbox.Editor
{
    /// <summary>底部指令台的隔离UI验证；不点击网络命令、不读取用户凭据。</summary>
    public static class SandboxSelectedUnitChecks
    {
        private const BindingFlags Private = BindingFlags.Instance | BindingFlags.NonPublic;
        private static int checks;
        private static void Set(object target, string field, object value) => target.GetType().GetField(field, Private).SetValue(target, value);
        private static object Call(object target, string method, params object[] args) => target.GetType().GetMethod(method, Private).Invoke(target, args);
        private static void Check(bool value, string detail)
        {
            if (!value) throw new InvalidOperationException("Selected unit controls: " + detail);
            checks++;
        }
        private static SandboxServerUnit Unit(string id, string side) => new SandboxServerUnit {
            unit_id = id, name = id, side = side, unit_type = "ground", life_id = id + "-life",
            durability = 84, max_durability = 100, energy = 73, ammo = 59, max_ammo = 60,
            speed_m_per_minute = 400, position = new SandboxServerPosition { x = "10", y = "10" },
            interaction_action = "attack", interaction_target_id = "B-G01"
        };
        [MenuItem("穹图/军队/验证底部指令台")]
        public static void Run()
        {
            checks = 0;
            var go = new GameObject("IsolatedSelectedUnitChecks");
            try
            {
                var hud = go.AddComponent<SandboxHudController>();
                var client = go.AddComponent<SandboxServerClient>();
                var root = new VisualElement();
                var view = new SandboxServerView {
                    role = "red", game = new SandboxServerGame { title = "UI fixture" },
                    clock = new SandboxServerClock { phase = "paused" }, spatial_test = true,
                    capabilities = new SandboxServerCapabilities { can_move_unit = true, can_test_movement = true },
                    unit_interactions = new SandboxServerUnitInteractions { enabled = true },
                    units = new[] { Unit("R-G01", "red") }, contacts = new[] { Unit("B-G01", "blue") },
                    conditions = Array.Empty<SandboxServerCondition>(), decisions = new SandboxServerDecisions(),
                    tasks = Array.Empty<SandboxServerTask>(), camps = Array.Empty<SandboxServerCamp>(),
                    timeline = Array.Empty<SandboxServerRecord>()
                };
                typeof(SandboxServerClient).GetProperty("View").SetValue(client, view);
                typeof(SandboxServerClient).GetProperty("Healthy").SetValue(client, true);
                Set(hud, "root", root); Set(hud, "serverMode", true); Set(hud, "serverClient", client);
                Set(hud, "role", SandboxRole.Red); Set(hud, "projection", SandboxServerProjection.Convert(view));
                Call(hud, "RefreshSelectedUnitControls");
                Check(root.Q("selected-unit-controls") == null, "no implicit controls for default selection");
                Set(hud, "controlledUnitId", "R-G01"); Call(hud, "RefreshSelectedUnitControls");
                var panel = root.Q("selected-unit-controls");
                Check(panel is ScrollView, "bottom controls are scrollable");
                Check(panel.ClassListContains("ui-blocker"), "pointer does not fall through to map");
                string texts = string.Join("\n", panel.Query<Label>().ToList().Select(item => item.text));
                Check(texts.Contains("84") && texts.Contains("73") && texts.Contains("59"), "authoritative resources visible");
                foreach (string label in new[] { "移动到…", "停止移动", "返回兵营", "攻击目标", "兵营补充", "取消任务" })
                    Check(panel.Query<Button>().ToList().Single(button => button.text == label).enabledInHierarchy, "enabled own action: " + label);
                Check(texts.Contains("旧版单位交互"), "legacy mode cannot masquerade as new rulebook mode");
                var overlay = new VisualElement { name = "test-modal-backdrop" }; root.Add(overlay);
                Call(hud, "RefreshSelectedUnitControls");
                Check(root.IndexOf(overlay) > root.IndexOf(panel), "refresh does not lift controls over a modal");
                typeof(SandboxServerClient).GetProperty("Healthy").SetValue(client, false);
                Call(hud, "RefreshSelectedUnitControls");
                Check(panel.Query<Button>().ToList().Where(button => button.text == "攻击目标" || button.text == "移动到…")
                    .All(button => !button.enabledInHierarchy), "offline controls cannot submit");
                typeof(SandboxServerClient).GetProperty("Healthy").SetValue(client, true);
                Set(hud, "controlledUnitId", "B-G01"); Call(hud, "RefreshSelectedUnitControls");
                Check(!panel.Query<Button>().ToList().Any(button => button.text == "攻击目标" || button.text == "移动到…"), "enemy contacts are read-only");
                string labelText = (string)Call(hud, "ServerUnitLabel", "R-G01");
                Check(labelText.Contains("血量 84/100") && labelText.Contains("弹药 59/60") && labelText.Contains("攻击 → B-G01"), "unit label shows resources and visible target");
                view.units[0].interaction_target_id = "";
                Check(((string)Call(hud, "ServerUnitLabel", "R-G01")).Contains("目标当前不可见"), "hidden target never guessed");
                Set(hud, "controlledUnitId", "missing-unit"); Call(hud, "RefreshSelectedUnitControls");
                Check(root.Q("selected-unit-controls") == null, "removed unit closes controls");
                Set(hud, "controlledUnitId", "R-G01"); Call(hud, "RefreshSelectedUnitControls");
                Call(hud, "CloseSelectedUnitControls");
                Check(root.Q("selected-unit-controls") == null, "explicit close removes controls");
                var world = go.AddComponent<SandboxWorld>();
                Set(world, "mapPoints", Array.Empty<SandboxMapPoint>());
                Set(hud, "world", world);
                var annotations = new VisualElement { name = "mapAnnotations" };
                root.Add(annotations);
                var support = Unit("R-S01", "red");
                support.unit_type = "support";
                view.units = new[] { view.units[0], support };
                view.fivepoint = new SandboxFivepointView { field_deliveries = new[] {
                    new SandboxFieldDelivery { source_id = "R-S01", target_id = "R-G01", category = "hp", amount = "1" }
                } };
                Set(hud, "projection", SandboxServerProjection.Convert(view));
                Call(hud, "RebuildMapLabels");
                var captions = annotations.Query<Label>().ToList().Select(label => label.text).ToArray();
                Check(captions.Any(text => text != null && text.Contains("R-S01") && text.Contains("维修材料库存 −1"))
                    && captions.Any(text => text != null && text.Contains("R-G01") && text.Contains("耐久 +1")),
                    "同一实际维修量显示在正确的供需单位");
                Check(annotations.Q(className: "map-annotations") != null, "有交付的播放步建立补给连线层");
                view.fivepoint.field_deliveries = null;
                Call(hud, "RebuildMapLabels");
                Check(annotations.Q(className: "map-annotations") == null && !annotations.Query<Label>().ToList()
                    .Any(label => label.text?.Contains("耐久 +1") == true), "旧快照或无交付帧清除补给连线与标签");
                var drone = Unit("R-U01", "red");
                drone.unit_type = "recon";
                view.units = new[] { drone };
                view.fivepoint.second = 15;
                view.fivepoint.recon_samples = new[] { new SandboxReconSample { unit_id = drone.unit_id,
                    observing = true, radius_m = 1000, contact_ids = new[] { "B-G01" } } };
                view.fivepoint.display_contacts = new[] {
                    new SandboxFivepointContact { unit_id = "B-G01", current = true, hp = "168/5", observed_second = 15 },
                    new SandboxFivepointContact { unit_id = "B-S01", current = true, hp = "60", observed_second = 15 },
                    new SandboxFivepointContact { unit_id = "B-U01", hp = "20", observed_second = 5 }
                };
                Set(hud, "projection", SandboxServerProjection.Convert(view));
                Set(hud, "controlledUnitId", drone.unit_id);
                Call(hud, "RefreshSelectedUnitControls");
                panel = root.Q("selected-unit-controls");
                texts = string.Join("\n", panel.Query<Label>().ToList().Select(item => item.text));
                Check(texts.Contains("本机发现 1 个目标 · 观察半径上限 1000 米")
                    && texts.Contains("本方可见 2 · 失视记录 1"), "本机与共享计数分别取自播放帧");
                Check(texts.Contains("本机观察 · B-G01 · 耐久 33.60") && texts.Contains("本方共享 · B-S01")
                    && texts.Contains("最后发现 · B-U01 · 耐久 20.00 · 5 秒"), "区分观察来源及最后发现时刻");
                view.fivepoint.recon_samples = null;
                Call(hud, "RefreshSelectedUnitControls");
                texts = string.Join("\n", panel.Query<Label>().ToList().Select(item => item.text));
                Check(texts.Contains("此帧仅保存阵营共享记录") && !texts.Contains("本机观察 ·"), "旧回放仅展示已保存的信息");
                Check(!client.HasPending && !client.Busy && client.RecentLogs.Count == 0, "all checks issue zero network commands");
                Debug.Log("[SelectedUnitChecks] PASS " + checks + " checks; isolated UI, zero user-game writes");
            }
            finally { UnityEngine.Object.DestroyImmediate(go); }
        }
    }
}
