using System;
using System.Linq;
using UnityEngine.UIElements;

namespace Qiongtu.Sandbox
{
    /// <summary>显式选中单位的底部指令台；仅复用授权命令，不在前端修改任何战斗数值。</summary>
    public sealed partial class SandboxHudController
    {
        private VisualElement selectedUnitControls;
        private string controlledUnitId;

        private void CloseSelectedUnitControls()
        {
            controlledUnitId = null;
            selectedUnitControls?.RemoveFromHierarchy();
            selectedUnitControls = null;
        }

        private void OpenSelectedUnitControls(SandboxUnitData unit)
        {
            ClosePanel(); CloseArmy(); CancelArmyCommand();
            controlledUnitId = unit.id;
            RefreshSelectedUnitControls();
        }

        private void RefreshSelectedUnitControls()
        {
            if (controlledUnitId == null || root == null) return;
            var unit = projection?.units.FirstOrDefault(item => item.id == controlledUnitId);
            if (unit == null) { CloseSelectedUnitControls(); return; }
            if (selectedUnitControls == null)
            {
                selectedUnitControls = new ScrollView(ScrollViewMode.Vertical) { name = "selected-unit-controls" };
                selectedUnitControls.AddToClassList("selected-unit-controls");
                selectedUnitControls.AddToClassList("ui-blocker");
                var style = UnityEngine.Resources.Load<StyleSheet>("Sandbox/SandboxUnitControls");
                if (style != null) selectedUnitControls.styleSheets.Add(style);
                root.Add(selectedUnitControls);
            }
            selectedUnitControls.Clear();
            var heading = new VisualElement(); heading.AddToClassList("selected-unit-heading"); selectedUnitControls.Add(heading);
            AddText(heading, unit.id + " · " + unit.name, "army-unit-title");
            AddButton(heading, "收起", () => { CancelArmyCommand(); CloseSelectedUnitControls(); }, "army-unit-action");
            AddText(selectedUnitControls, UnitResourceText(unit), "selected-unit-resources");
            if (unit.type == SandboxUnitType.Recon && role == unit.side && serverClient?.View?.fivepoint != null)
                AddReconReport(selectedUnitControls, serverClient.View.fivepoint, unit.id);
            if (ManualBattle != null)
            {
                AddManualUnitControls(selectedUnitControls, unit);
                return;
            }
            bool own = role == SandboxRole.Host || unit.side == role;
            if (!own)
            {
                AddText(selectedUnitControls, "敌方 · 仅展示当前授权情报，不能下达指令。", "army-footnote");
                AddButton(selectedUnitControls, "跟随观察", () => cameraRig.Follow(unit.id), "army-unit-action");
                return;
            }
            bool synchronized = !serverMode || (serverClient.Healthy && !serverClient.Busy && !serverClient.HasPending);
            bool alive = !serverMode || unit.health > 0 || !unit.hasCombatResources;
            var actions = new VisualElement(); actions.AddToClassList("selected-unit-actions"); selectedUnitControls.Add(actions);
            string restriction = ArmyMoveRestriction();
            var move = AddButton(actions, "移动到…", () => { movementMode = "move"; BeginMove(unit.id); }, "army-unit-action");
            move.SetEnabled(synchronized && alive && restriction.Length == 0);
            move.tooltip = restriction;
            if (serverMode && serverClient.View?.spatial_test == true)
            {
                AddButton(actions, "停止移动", () => SubmitMovement(unit.id, "stop_move"), "army-unit-action")
                    .SetEnabled(synchronized && alive && restriction.Length == 0);
                AddButton(actions, "返回兵营", () => SubmitMovement(unit.id, "return_to_barracks"), "army-unit-action")
                    .SetEnabled(synchronized && alive && restriction.Length == 0);
            }
            var interactions = new VisualElement(); selectedUnitControls.Add(interactions);
            AddUnitInteractionActions(interactions, unit);
            interactions.SetEnabled(synchronized && alive);
            var observation = new VisualElement(); observation.AddToClassList("selected-unit-actions"); selectedUnitControls.Add(observation);
            AddButton(observation, "跟随观察", () => cameraRig.Follow(unit.id), "army-unit-action");
            AddButton(observation, "部队管理", () => { CloseSelectedUnitControls(); OpenArmyManagement(unit.side, unit.type); }, "army-unit-action");
            AddText(selectedUnitControls, !serverMode ? "离线预览 · 不产生数据库战斗裁决。"
                : serverClient.View?.unit_interactions?.enabled == true
                    ? "旧版单位交互 · 指令即时登记，推进后执行；不是总册手动双提交模式。"
                    : "部署阶段可试走；总册手动战斗尚待完整执行器验收，不会调用旧裁决冒充新模式。", "army-footnote");
            // 不BringToFront：后来打开的设置、目标选择及确认遮罩必须覆盖整个指令台。
        }

        /// <summary>按播放步列出本机观察、本方共享及最后发现记录。</summary>
        /// <param name="panel">选中己方无人机的详情面板。</param>
        /// <param name="frame">当前席位已播放的完整帧。</param>
        /// <param name="unitId">当前选中的无人机编号。</param>
        private void AddReconReport(VisualElement panel, SandboxFivepointView frame, string unitId)
        {
            var sample = frame.recon_samples?.FirstOrDefault(item => item.unit_id == unitId);
            var contacts = frame.display_contacts ?? Array.Empty<SandboxFivepointContact>();
            var localIds = sample?.contact_ids ?? Array.Empty<string>();
            AddText(panel, $"侦察观察 · {frame.second} 秒", "army-unit-title");
            string status = sample == null ? "此帧仅保存阵营共享记录"
                : !sample.observing ? "本步未执行观察"
                : $"本机发现 {localIds.Length} 个目标" + (sample.radius_m > 0 ? $" · 观察半径上限 {sample.radius_m:0} 米" : "");
            AddText(panel, status, "army-current");
            int current = contacts.Count(contact => contact.current);
            AddText(panel, $"本方可见 {current} · 失视记录 {contacts.Length - current}", "army-current");
            foreach (var contact in contacts.OrderByDescending(item => item.current).ThenBy(item => item.unit_id, StringComparer.Ordinal))
            {
                string source = !contact.current ? "最后发现" : localIds.Contains(contact.unit_id) ? "本机观察" : "本方共享";
                AddText(panel, $"{source} · {contact.unit_id} · 耐久 {SandboxFivepointView.Display(contact.hp)}"
                    + $" · {contact.observed_second} 秒 · ({contact.x:0.#}, {contact.z:0.#}) 米", "army-footnote");
            }
        }
    }
}
