using System.Collections.Generic;
using System.Linq;
using UnityEngine;
using UnityEngine.UIElements;

namespace Qiongtu.Sandbox
{
    public sealed partial class SandboxHudController
    {
        private sealed class PreviewVehicle
        {
            public SandboxUnitView model;
            public Label marker;
            public string caption;
            public Vector2 start;
            public float firstMove = -1, arrival = -1;
        }

        private readonly List<PreviewVehicle> previewVehicles = new List<PreviewVehicle>();
        private Button movementPreviewButton;
        private Label movementPreviewReport;
        private Vector2 previewDestination;
        private float previewStarted;
        private bool previewFinished;

        /// <summary>仅从主持人当前播放帧复制双方各两辆履带单位，以固定时长检查移动显示。</summary>
        private void ToggleMovementPreview()
        {
            if (previewVehicles.Count > 0)
            {
                ClearMovementPreview();
                RefreshFivepointPanel();
                return;
            }
            movementPreviewReport.style.display = DisplayStyle.Flex;
            if (!serverClient.Healthy || serverClient.View?.role != "host" || serverClient.View.fivepoint == null)
            { movementPreviewReport.text = "请等待主持人视图连接"; return; }
            var point = world.MapPoints.FirstOrDefault(item => item.id == "P-05" && item.kind == "capture");
            if (point == null) { movementPreviewReport.text = "当前地图缺少 P-05"; return; }
            var vehicles = new List<SandboxUnitData>();
            foreach (var side in new[] { SandboxRole.Red, SandboxRole.Blue })
            {
                var pair = projection.units.Where(unit => unit.type == SandboxUnitType.Ground && unit.side == side
                    && unit.health > 0 && world.FindUnit(unit.id) != null).OrderBy(unit => unit.id).Take(2).ToArray();
                if (pair.Length < 2)
                { movementPreviewReport.text = RoleLabel(side) + "当前可显示的履带单位不足两辆"; return; }
                vehicles.AddRange(pair);
            }
            var destination = SandboxWorld.Surface(point.x, point.z);
            previewDestination = new Vector2(point.x, point.z);
            var bounds = new Bounds(destination, Vector3.one * 25);
            previewStarted = Time.time;
            foreach (var source in vehicles)
            {
                var model = world.CreateMovementPreview(source, destination, 12f);
                var position = model.transform.position;
                bounds.Encapsulate(position);
                var marker = new Label("测试 · " + source.id) { pickingMode = PickingMode.Ignore };
                marker.AddToClassList("map-label");
                marker.AddToClassList(source.side == SandboxRole.Red ? "red-text" : "blue-text");
                marker.style.position = Position.Absolute;
                root.Add(marker);
                previewVehicles.Add(new PreviewVehicle { model = model, marker = marker, caption = source.id,
                    start = new Vector2(position.x, position.z) });
            }
            fivepointPanel.BringToFront();
            cameraRig.FrameMovementPreview(bounds);
            movementPreviewButton.text = "结束并清除副本";
            UpdatePreviewReport();
            RefreshFivepointPanel();
        }

        /// <summary>逐帧读取模型的平面坐标，分别记录首次位移与抵达时间。</summary>
        private void TickMovementPreview()
        {
            if (previewVehicles.Count == 0) return;
            bool changed = false;
            float elapsed = Time.time - previewStarted;
            for (int index = 0; index < previewVehicles.Count; index++)
            {
                var vehicle = previewVehicles[index];
                var position = vehicle.model.transform.position;
                var planar = new Vector2(position.x, position.z);
                if (!previewFinished && vehicle.firstMove < 0 && Vector2.Distance(planar, vehicle.start) > .01f)
                { vehicle.firstMove = elapsed; changed = true; }
                if (!previewFinished && vehicle.arrival < 0 && Vector2.Distance(planar, previewDestination) < .1f)
                { vehicle.arrival = elapsed; changed = true; }
                var screen = cameraRig.WorldToScreen(vehicle.model.MapLabelPosition);
                vehicle.marker.style.display = screen.z > 0 ? DisplayStyle.Flex : DisplayStyle.None;
                var anchor = RuntimePanelUtils.ScreenToPanel(root.panel, new Vector2(screen.x, Screen.height - screen.y));
                // 四辆车抵达同一点后，按阵营与序号错开放置标签。
                float width = vehicle.marker.layout.width;
                vehicle.marker.style.left = anchor.x + (index < 2 || float.IsNaN(width) ? 4 : -width - 4);
                vehicle.marker.style.top = anchor.y - 22 + (index % 2) * 23;
            }
            if (!previewFinished && (previewVehicles.All(vehicle => vehicle.arrival >= 0) || elapsed >= 20f))
            { previewFinished = true; changed = true; foreach (var vehicle in previewVehicles) vehicle.model.HoldPosition(); }
            if (changed) UpdatePreviewReport();
        }

        private void UpdatePreviewReport()
        {
            string heading = previewFinished ? $"已到达 {previewVehicles.Count(vehicle => vehicle.arrival >= 0)}/4" : "测试中";
            movementPreviewReport.text = "P-05 · 直线移动显示测试 · " + heading + "\n" + string.Join("\n",
                previewVehicles.Select(vehicle => vehicle.caption + " · 首移 "
                    + (vehicle.firstMove < 0 ? "未观测" : vehicle.firstMove.ToString("0.00") + " 秒")
                    + " · " + (vehicle.arrival < 0 ? (previewFinished ? "未到达" : "途中") : vehicle.arrival.ToString("0.00") + " 秒到达")));
        }

        /// <summary>清理本地显示副本与测量结果，切换席位和分支时同步清理。</summary>
        private void ClearMovementPreview()
        {
            foreach (var vehicle in previewVehicles)
            {
                vehicle.marker.RemoveFromHierarchy();
                if (vehicle.model != null) { vehicle.model.gameObject.SetActive(false); Destroy(vehicle.model.gameObject); }
            }
            previewVehicles.Clear();
            previewFinished = false;
            if (movementPreviewReport != null) movementPreviewReport.text = "";
            if (movementPreviewButton != null) movementPreviewButton.text = "双方履带副本 → P-05（仅移动测试）";
        }
    }
}
