using System.Linq;
using System;
using System.Collections.Generic;
using UnityEngine;
using UnityEngine.Rendering;

namespace Qiongtu.Sandbox
{
    /// <summary>构建独立的低多边形三维沙盘，只负责静态场景与角色投影表现。</summary>
    public sealed class SandboxWorld : MonoBehaviour
    {
        private readonly Dictionary<string, SandboxUnitView> unitViews = new Dictionary<string, SandboxUnitView>();
        private readonly Dictionary<string, string> movementPlaybackTokens = new Dictionary<string, string>();
        private readonly List<Material> ownedMaterials = new List<Material>();
        private readonly List<Mesh> ownedMeshes = new List<Mesh>();
        private Transform unitRoot;
        private SandboxAttackPlayback attackPlayback;
        private readonly Dictionary<string, GameObject> barracksViews = new Dictionary<string, GameObject>();
        private LineRenderer barracksSelectionRing;
        private SandboxBarracksData[] visibleBarracks = new SandboxBarracksData[0];
        private readonly HashSet<string> spawnFromBarracks = new HashSet<string>();
        public Transform FindBarracks(string id) => barracksViews.TryGetValue(id, out var camp) ? camp.transform : null;
        public void AnimateBarracksSpawns(IEnumerable<string> ids) { foreach (string id in ids) spawnFromBarracks.Add(id); }
        private GameObject routes;
        private GameObject grid;
        private GameObject facilities;
        private GameObject captureMarkers;
        private GameObject fivepointMarkers;
        private SandboxMapPoint[] legacyMapPoints;
        private readonly Dictionary<string, LineRenderer> fivepointRings = new Dictionary<string, LineRenderer>();
        private readonly Dictionary<string, LineRenderer> observedContactRings = new Dictionary<string, LineRenderer>();
        private GameObject deploymentMarkers;
        private SandboxMapPoint[] mapPoints;
        private LineRenderer selectionRing;
        private LineRenderer selectionProjection;
        private LineRenderer visionRange;
        private LineRenderer attackRange;
        private LineRenderer serviceRange;
        private Vector3 rangeRadii;
        private Vector3 lastRangeCenter;
        private bool rangesVisible;
        private bool rangesDirty;
        private int reconPulseStep = -1;
        private float reconPulseStart;
        private Material redMaterial;
        private Material blueMaterial;
        private Material darkMaterial;
        private Material metalMaterial;
        private static SandboxMapData mapDefinition;
        private GameObject mapRoot;
        private SandboxArmyNavigation navigation;
        private string selectedUnit;
        private readonly HashSet<string> relocated = new HashSet<string>();

        /// <summary>当前公开的稳定地图标记。</summary>
        public SandboxMapPoint[] MapPoints => mapPoints ?? Definition.points;
        /// <summary>仅供只读回放复制的静态地图，不包含实时单位。</summary>
        public GameObject ReplayMapSource => mapRoot;
        /// <summary>实际显示地图范围，供相机取景与边界限制共用。</summary>
        public Vector2 MapSize => new Vector2(Definition.width, Definition.length);

        /// <summary>设施及其文字标记是否可见。</summary>
        public bool FacilitiesVisible { get; private set; } = true;

        /// <summary>加载当前固定地图并共用同一套高度与标记。</summary>
        private static SandboxMapData Definition => mapDefinition ?? (mapDefinition = SandboxMapFactory.LoadDefinition());

        /// <summary>装配同源地图资源与单位显示层，支持复用编辑器保存的地图。</summary>
        /// <param name="existingMap">已保存的静态地图；为空时从网格数据创建。</param>
        public void Initialize(GameObject existingMap = null)
        {
            redMaterial = CreateMaterial("RedUnit", new Color(0.86f, 0.38f, 0.27f));
            blueMaterial = CreateMaterial("BlueUnit", new Color(0.27f, 0.57f, 0.76f));
            darkMaterial = CreateMaterial("Graphite", new Color(0.11f, 0.15f, 0.15f));
            metalMaterial = CreateMaterial("SoftMetal", new Color(0.64f, 0.68f, 0.61f));
            SandboxMapData definition = Definition;
            if (existingMap != null)
            {
                SandboxMapAnchor anchor = existingMap.GetComponent<SandboxMapAnchor>();
                if (anchor == null || anchor.mapId != definition.mapId || anchor.contentHash != definition.contentHash)
                    throw new InvalidOperationException("场景地图版本与资源不同，请重新生成作战沙盘场景");
                mapRoot = existingMap;
            }
            else
            {
                SandboxMapGeometryData geometry = SandboxMapFactory.LoadGeometry(definition);
                mapRoot = SandboxMapFactory.Build(definition, geometry, ownedMeshes, ownedMaterials);
            }
            mapRoot.transform.SetParent(transform, false);
            routes = mapRoot.transform.Find("routes").gameObject;
            SandboxMapFactory.ApplyRoadGrading(definition, mapRoot.transform, ownedMeshes);
            SandboxMapFactory.AddRoadConnections(definition, routes.transform, ownedMeshes);
            grid = mapRoot.transform.Find("grid").gameObject;
            facilities = mapRoot.transform.Find("facilities").gameObject;
            BuildCaptureMarkers(definition);
            BuildDeploymentMarkers(definition);
            unitRoot = NewGroup("ProjectedUnits").transform;
            selectionRing = CreateLine("SelectionRing", unitRoot, Circle(Vector3.zero, 2.1f), 0.1f, new Color(0.89f, 0.88f, 0.56f));
            selectionRing.gameObject.SetActive(false);
            selectionProjection = CreateLine("SelectionProjection", unitRoot, new Vector3[2], .09f, new Color(.89f, .88f, .56f));
            selectionProjection.gameObject.SetActive(false);
            barracksSelectionRing = CreateLine("BarracksSelectionRing", unitRoot, Circle(Vector3.zero, 15), .35f, new Color(.89f, .88f, .56f));
            barracksSelectionRing.gameObject.SetActive(false);
            visionRange = CreateLine("VisionRange", unitRoot, new Vector3[0], 3, new Color(.35f, .8f, .9f));
            attackRange = CreateLine("AttackRange", unitRoot, new Vector3[0], 3, new Color(.95f, .65f, .3f));
            serviceRange = CreateLine("ServiceRange", unitRoot, new Vector3[0], 3, new Color(.45f, .9f, .5f));
            SetUnitRanges(false, 0, 0, 0);
        }

        /// <summary>按新的角色投影更新场景，移除不再允许显示的对象。</summary>
        /// <param name="projection">当前有效的角色投影。</param>
        /// <param name="authoritative">是否直接采用后端坐标，避免客户端动画改写权威位置。</param>
        /// <param name="movementPaths">后端已确认的本步实际轨迹。</param>
        /// <param name="serverUnits">同一播放帧中的可见单位。</param>
        /// <param name="serverView">当前播放帧及分支身份。</param>
        /// <param name="upcomingFrame">已缓存的下一帧，只用于当前动画段的运动。</param>
        /// <param name="preparationTestUnitId">使用慢速回放的部署移动测试单位。</param>
        /// <param name="playbackRate">当前确认动画段的观看倍率。</param>
        public void ApplyProjection(SandboxProjection projection, bool authoritative = false, SandboxServerMovementPath[] movementPaths = null, SandboxServerUnit[] serverUnits = null, SandboxServerView serverView = null, SandboxServerView upcomingFrame = null, string preparationTestUnitId = null, float playbackRate = 1)
        {
            bool fivepoint = authoritative && serverView?.fivepoint != null;
            bool playingSegment = fivepoint && upcomingFrame?.fivepoint != null
                && upcomingFrame.context.branch_id == serverView.context.branch_id
                && upcomingFrame.fivepoint.step == upcomingFrame.fivepoint.NextFrameStep(serverView.fivepoint.step);
            var nextUnits = playingSegment ? SandboxServerProjection.Convert(upcomingFrame).units : null;
            if (attackPlayback == null)
            {
                var effects = new GameObject("Committed attack playback"); effects.transform.SetParent(transform, false);
                attackPlayback = effects.AddComponent<SandboxAttackPlayback>();
                attackPlayback.Initialize((id, life) => unitViews.TryGetValue(id, out var item) && item.LifeId == life && !item.IsGarrisoned ? item.CombatActor : null);
            }
            attackPlayback.Apply(serverView);
            bool layoutChanged = ApplyBarracks(projection.barracks ?? new SandboxBarracksData[0]);
            var allowed = new HashSet<string>();
            int spawnIndex = 0;
            foreach (SandboxUnitData unit in projection.units)
            {
                allowed.Add(unit.id);
                var serverUnit = serverUnits == null ? null : Array.Find(serverUnits, item => item.unit_id == unit.id);
                if (unitViews.TryGetValue(unit.id, out SandboxUnitView oldView) && serverUnit != null && oldView.LifeId != serverUnit.life_id)
                {
                    oldView.ReleaseRoute(); oldView.gameObject.SetActive(false); ReleaseUnitObject(oldView.gameObject);
                    unitViews.Remove(unit.id); movementPlaybackTokens.Remove(unit.id);
                }
                if (!unitViews.TryGetValue(unit.id, out SandboxUnitView view))
                {
                    view = BuildUnit(unit);
                    unitViews.Add(unit.id, view);
                    if (spawnFromBarracks.Remove(unit.id))
                    {
                        var camp = System.Array.Find(visibleBarracks, item => item.id == unit.barracksId);
                        if (camp != null) view.SpawnAt(ArmyPosition(camp.x, SandboxArmyLayout.ExitZ(camp.z), unit.type), spawnIndex++ * .45f);
                    }
                }
                view.LifeId = serverUnit?.life_id;
                view.SetDestroyed(unit.hasCombatResources && unit.health <= 0 && !attackPlayback.HasPendingDeath(unit.id, view.LifeId));
                view.SetDocked(unit.docked);
                Vector3 position = ArmyPosition(unit.x, unit.z, unit.docked ? SandboxUnitType.Ground : unit.type);
                view.SetFlightState(authoritative ? serverUnit?.flight_state : null);
                if (authoritative && unit.type == SandboxUnitType.Recon && !view.IsAirborne)
                    position.y = Surface(position.x, position.z).y + SandboxUnitView.GroundClearance;
                SandboxServerMovementPath movement = movementPaths == null ? null : System.Array.Find(movementPaths, item => item.unit_id == unit.id);
                if (fivepoint)
                {
                    float frameSeconds = (upcomingFrame?.fivepoint == null ? 5f : Mathf.Max(5, upcomingFrame.fivepoint.second - serverView.fivepoint.second)) / playbackRate;
                    var nextUnit = nextUnits?.FirstOrDefault(candidate => candidate.id == unit.id);
                    var trace = nextUnit == null || upcomingFrame?.movement_paths == null ? null
                        : System.Array.Find(upcomingFrame.movement_paths, candidate => candidate.unit_id == unit.id);
                    string token = serverView.context.branch_id + ":" + serverView.fivepoint.step + (nextUnit == null ? "" : ":播放");
                    if (!movementPlaybackTokens.TryGetValue(unit.id, out string previous) || previous != token)
                    {
                        view.Relocate(position);
                        if (trace?.points != null && trace.points.Length > 1 && trace.mode != "reverse_move" &&
                            trace.offsets?.Length == trace.points.Length)
                        {
                            var legs = new SandboxPointLeg[trace.points.Length - 1];
                            for (int index = 1; index < trace.points.Length; index++)
                                legs[index - 1] = new SandboxPointLeg { x = trace.points[index].x, z = trace.points[index].z,
                                    seconds = trace.offsets[index] / playbackRate };
                            view.SetPointGameActor(new SandboxPointActor { x = trace.points[0].x, z = trace.points[0].z, trace = legs });
                        }
                        else if (trace?.points != null && trace.points.Length > 1)
                            view.PlayConfirmedTrace(System.Array.ConvertAll(trace.points, point => Surface(point.x, point.z)
                                + Vector3.up * (unit.type == SandboxUnitType.Recon ? SandboxUnitView.ReconAltitude : SandboxUnitView.GroundClearance)).ToList(), trace.mode == "reverse_move", frameSeconds);
                        else if (nextUnit != null)
                        {
                            Vector3 endpoint = ArmyPosition(nextUnit.x, nextUnit.z, unit.type);
                            if (!view.HasTarget(endpoint))
                                view.PlayConfirmedTrace(new List<Vector3> { position, endpoint }, false, frameSeconds);
                        }
                        movementPlaybackTokens[unit.id] = token;
                    }
                    view.SetGarrisoned(serverUnit?.in_barracks == true);
                }
                else if (authoritative)
                {
                    string token = movement == null ? "" : movement.route_id + ":" + movement.trace_sequence;
                    bool known = movementPlaybackTokens.TryGetValue(unit.id, out string previous);
                    if (known && token != previous && movement?.points != null && movement.points.Length > 1)
                    {
                        float seconds = movement.deployment_test && unit.id == preparationTestUnitId ? 1.5f : .8f;
                        view.PlayConfirmedTrace(System.Array.ConvertAll(movement.points, point => Surface(point.x, point.z)
                            + Vector3.up * (unit.type == SandboxUnitType.Recon ? SandboxUnitView.ReconAltitude : SandboxUnitView.GroundClearance)).ToList(), movement.mode == "reverse_move", seconds);
                    }
                    else if (!known || token != previous || !view.IsMoving && !view.HasTarget(position)) view.Relocate(position);
                    movementPlaybackTokens[unit.id] = token;
                    if (movement?.route_points != null) view.SetConfirmedRoute(System.Array.ConvertAll(movement.route_points, point => Surface(point.x, point.z) + Vector3.up * 1.5f).ToList());
                    view.SetGarrisoned(serverUnits != null && System.Array.Exists(serverUnits, item => item.unit_id == unit.id && item.in_barracks));
                }
                else if (relocated.Remove(unit.id)) view.Relocate(position);
                else if (!view.HasTarget(position) || layoutChanged && unit.type != SandboxUnitType.Recon)
                {
                    if (!view.HasPosition || unit.type == SandboxUnitType.Recon) view.SetTarget(position);
                    else
                    {
                        List<Vector3> path = Navigation.FindPath(view.transform.position, position);
                        // An unreachable demo target must not produce a straight line through water or buildings.
                        if (path != null) view.SetTarget(position, path, layoutChanged);
                        else if (layoutChanged) view.HoldPosition();
                    }
                }
            }
            foreach (string unitId in new List<string>(unitViews.Keys))
            {
                if (allowed.Contains(unitId)) continue;
                // 立即禁用命中与渲染，再在帧末销毁，避免角色切换时泄露旧对象。
                unitViews[unitId].ReleaseRoute();
                unitViews[unitId].gameObject.SetActive(false);
                ReleaseUnitObject(unitViews[unitId].gameObject);
                unitViews.Remove(unitId);
            }
        }

        private bool ApplyBarracks(SandboxBarracksData[] camps)
        {
            bool changed = camps.Length != visibleBarracks.Length || System.Array.Exists(camps, camp => !System.Array.Exists(visibleBarracks, old => old.id == camp.id && old.x == camp.x && old.z == camp.z));
            visibleBarracks = camps;
            var allowed = new HashSet<string>(); var footprints = new List<Bounds>();
            foreach (var camp in camps)
            {
                allowed.Add(camp.id);
                if (!barracksViews.TryGetValue(camp.id, out var model))
                {
                    model = SandboxBarracksModel.Build(camp.type, camp.side == SandboxRole.Red ? redMaterial : blueMaterial, metalMaterial, darkMaterial, metalMaterial);
                    model.name = camp.id; model.transform.SetParent(unitRoot, false); barracksViews.Add(camp.id, model);
                    // One stable pick volume; decorative parts keep their colliders disabled.
                    var pick = model.AddComponent<BoxCollider>();
                    pick.center = new Vector3(0, 4, 0); pick.size = new Vector3(17, 8, 17);
                }
                Vector3 position = ArmyPosition(camp.x, camp.z, SandboxUnitType.Ground);
                model.transform.position = position;
                footprints.Add(new Bounds(position + new Vector3(0, 2, -1) * SandboxArmyLayout.ModelScale, new Vector3(14, 8, 9) * SandboxArmyLayout.ModelScale));
            }
            foreach (string id in new List<string>(barracksViews.Keys))
                if (!allowed.Contains(id)) { barracksViews[id].SetActive(false); ReleaseUnitObject(barracksViews[id]); barracksViews.Remove(id); }
            Navigation.SetBarracks(footprints);
            return changed;
        }

        // Test terrain and the complete ten-slot rally area even for aerial units: buildings need dry ground.
        public bool CanPlaceBarracks(SandboxUnitType type, SandboxRole side, float x, float z, out string message)
        {
            message = "请选择平坦空地，避开水面、建筑、单位和地图边界";
            if (!SandboxArmyLayout.Contains(x, z)) return false;
            string own = DemoSandboxViewSource.BarracksId(side, type);
            Vector3 center = ArmyPosition(x, z, SandboxUnitType.Ground);
            foreach (var camp in visibleBarracks)
                if (camp.id != own && SandboxArmyLayout.Overlaps(x, z, camp.x, camp.z)) return false;
            float extent = 10 * SandboxArmyLayout.ModelScale;
            for (float dx = -extent; dx <= extent; dx += 2.5f) for (float dz = -extent; dz <= extent; dz += 2.5f)
            {
                Vector3 p = ArmyPosition(x + dx / SandboxArmyLayout.MetersPerX, z + dz / SandboxArmyLayout.MetersPerZ, SandboxUnitType.Ground);
                if (!Navigation.IsTerrainWalkable(p) || Mathf.Abs(p.y - center.y) > 2.8f) return false;
            }
            foreach (var unit in unitViews.Values)
            {
                Vector3 delta = unit.transform.position - center;
                if (Mathf.Abs(delta.x) < extent && Mathf.Abs(delta.z) < extent) return false;
            }
            Vector3 exit = ArmyPosition(x, SandboxArmyLayout.ExitZ(z), SandboxUnitType.Ground);
            if (!Navigation.IsTerrainWalkable(exit)) return false;
            for (int i = 0; i < 10; i++)
            {
                Vector3 rally = ArmyPosition(DemoSandboxViewSource.RallyX(x, i, 10), DemoSandboxViewSource.RallyZ(z, i), SandboxUnitType.Ground);
                if (!Navigation.IsTerrainWalkable(rally) || type != SandboxUnitType.Recon && Navigation.FindPath(exit, rally) == null) return false;
            }
            message = ""; return true;
        }

        /// <summary>更换轮次时从新确认帧重置动画，避免沿用上一次的轨迹和特效。</summary>
        public void ResetFivepointVisualPlayback()
        {
            movementPlaybackTokens.Clear();
            if (attackPlayback != null) attackPlayback.ResetPlayback();
        }

        /// <summary>清除旧角色的对象引用及选中标记。</summary>
        public void ClearProjection()
        {
            if (attackPlayback != null) attackPlayback.Clear();
            foreach (SandboxUnitView view in unitViews.Values)
            {
                view.ReleaseRoute();
                view.gameObject.SetActive(false);
                ReleaseUnitObject(view.gameObject);
            }
            unitViews.Clear();
            movementPlaybackTokens.Clear();
            foreach (var camp in barracksViews.Values) { camp.SetActive(false); ReleaseUnitObject(camp); }
            barracksViews.Clear(); visibleBarracks = new SandboxBarracksData[0]; spawnFromBarracks.Clear();
            Navigation.SetBarracks(new List<Bounds>());
            selectionRing.gameObject.SetActive(false);
            selectionProjection.gameObject.SetActive(false);
            SelectBarracks(null);
            selectedUnit = null; relocated.Clear();
            SetUnitRanges(false, 0, 0, 0);
        }

        private static void ReleaseUnitObject(GameObject unit)
        {
#if UNITY_EDITOR
            if (!Application.isPlaying) { DestroyImmediate(unit); return; }
#endif
            Destroy(unit);
        }

        /// <summary>查找当前允许显示的单位变换。</summary>
        /// <param name="unitId">单位稳定标识。</param>
        /// <returns>当前显示对象；不存在时返回空。</returns>
        public Transform FindUnit(string unitId) => unitId != null && unitViews.TryGetValue(unitId, out SandboxUnitView view) ? view.transform : null;

        /// <summary>查询原单位是否还在播放已收到的移动轨迹。</summary>
        /// <param name="unitId">当前场景中的单位编号。</param>
        /// <returns>单位仍有待播放轨迹点时为真。</returns>
        public bool IsUnitAnimating(string unitId) =>
            unitId != null && unitViews.TryGetValue(unitId, out SandboxUnitView view) && view.IsMoving;

        /// <summary>在选中单位的地面位置显示观察标记。</summary>
        /// <param name="unitId">当前选中单位。</param>
        public void Select(string unitId)
        {
            if (selectedUnit != unitId) rangesDirty = true;
            selectedUnit = unitId;
            foreach (var entry in unitViews) entry.Value.ShowRoute(entry.Key == unitId);
            Transform target = FindUnit(unitId);
            selectionRing.gameObject.SetActive(target != null);
            UpdateSelectionProjection(target);
            if (target == null) return;
            Vector3 center = Surface(target.position.x, target.position.z) + Vector3.up * 0.3f;
            selectionRing.SetPositions(Circle(center, 2.1f * SandboxUnitView.ModelScale));
        }

        public string BarracksAt(Collider collider) => barracksViews.FirstOrDefault(entry => entry.Value.GetComponent<Collider>() == collider).Key;

        public void SelectBarracks(string id)
        {
            Transform target = id != null ? FindBarracks(id) : null;
            barracksSelectionRing.gameObject.SetActive(target != null);
            if (target != null)
                barracksSelectionRing.SetPositions(Circle(Surface(target.position.x, target.position.z) + Vector3.up * .5f, 15 * SandboxArmyLayout.ModelScale));
        }

        /// <summary>调整纯显示图层，不改变演示状态。</summary>
        /// <param name="layer">图层名称。</param>
        /// <param name="visible">是否可见。</param>
        public void SetLayer(string layer, bool visible)
        {
            GameObject target = layer == "grid" ? grid : layer == "routes" ? routes : facilities;
            target.SetActive(visible);
            if (layer == "facilities")
            {
                FacilitiesVisible = visible;
                captureMarkers.SetActive(visible);
                deploymentMarkers.SetActive(visible);
                foreach (string groupName in new[] { "markers", "settlement", "deployment", "village", "logistics", "central_village" })
                {
                    Transform group = mapRoot.transform.Find(groupName);
                    if (group != null) group.gameObject.SetActive(visible);
                }
            }
        }

        /// <summary>从同源五据点配置绘制有效占领面，归属和计分仍由服务器裁定。</summary>
        /// <param name="definition">当前米制地图，原有设施和任务标记保持原样。</param>
        private void BuildCaptureMarkers(SandboxMapData definition)
        {
            captureMarkers = NewGroup("CaptureMarkers");
            SandboxMapPoint[] captures = SandboxCaptureLayout.Load(definition).points;
            // 旧 TASK_A/B/C 留在底图数据支持历史模式，不冒充新版占领点。
            SandboxMapPoint[] visible = definition.points.Where(p => p.kind != "task").Concat(captures).ToArray();
            mapPoints = new SandboxMapPoint[visible.Length + definition.deploymentZones.Length];
            Array.Copy(visible, mapPoints, visible.Length);
            foreach (SandboxMapPoint point in captures)
            {
                Vector3[] boundary = SandboxCaptureLayout.Boundary(definition, point);
                CreateLine(point.id + "Outline", captureMarkers.transform, boundary, 12, new Color(0.12f, 0.15f, 0.12f));
                LineRenderer ring = CreateLine(point.id, captureMarkers.transform, boundary, 6, new Color(0.91f, 0.82f, 0.47f));
                ring.sharedMaterial.EnableKeyword("_EMISSION");
                ring.sharedMaterial.SetColor("_EmissionColor", new Color(0.45f, 0.36f, 0.12f));
                ring.sortingOrder = 1;
            }
        }

        /// <summary>仅更新规则叠加标记，不改动地图资产、道路、桥梁或地表。</summary>
        /// <param name="frame">当前完整播放帧的公开点位和本方合法观察。</param>
        public void ApplyFivepoint(SandboxFivepointView frame)
        {
            if (frame == null)
            {
                if (fivepointMarkers != null) fivepointMarkers.SetActive(false);
                if (legacyMapPoints != null) { mapPoints = legacyMapPoints; legacyMapPoints = null; }
                if (captureMarkers != null) captureMarkers.SetActive(true);
                return;
            }
            if (legacyMapPoints == null) legacyMapPoints = mapPoints;
            if (fivepointMarkers == null) fivepointMarkers = NewGroup("FivepointRuleMarkers");
            fivepointMarkers.SetActive(true);
            if (captureMarkers != null) captureMarkers.SetActive(false);
            var points = (frame.points ?? Array.Empty<SandboxFivepointPoint>()).Where(point => point.xy != null && point.xy.Length == 2).ToArray();
            mapPoints = (legacyMapPoints ?? Array.Empty<SandboxMapPoint>()).Where(point => point.kind != "capture")
                .Concat(points.Select(point => new SandboxMapPoint { id = point.point_id, name = point.point_id,
                    kind = "capture", x = point.xy[0], z = point.xy[1] })).ToArray();
            foreach (LineRenderer ring in fivepointRings.Values) ring.gameObject.SetActive(false);
            foreach (SandboxFivepointPoint point in points)
            {
                Color color = point.contested ? new Color(1, 0.85f, 0.2f) : point.owner == "red" ? new Color(0.95f, 0.3f, 0.25f)
                    : point.owner == "blue" ? new Color(0.25f, 0.6f, 1) : new Color(0.8f, 0.8f, 0.8f);
                var marker = new SandboxMapPoint { x = point.xy[0], z = point.xy[1] };
                if (!fivepointRings.TryGetValue(point.point_id, out LineRenderer ring))
                {
                    ring = CreateLine(point.point_id, fivepointMarkers.transform, CaptureBoundary(marker, 250), 6, color);
                    fivepointRings.Add(point.point_id, ring);
                }
                ring.gameObject.SetActive(true); ring.SetPositions(CaptureBoundary(marker, 250));
                ring.startColor = color; ring.endColor = color; ring.sharedMaterial.color = color;
            }
            foreach (LineRenderer ring in observedContactRings.Values) ring.gameObject.SetActive(false);
            foreach (SandboxFivepointContact contact in frame.display_contacts ?? Array.Empty<SandboxFivepointContact>())
            {
                Color color = contact.current ? new Color(1, 0.45f, 0.2f) : new Color(0.55f, 0.55f, 0.55f);
                Vector3[] boundary = CaptureBoundary(new SandboxMapPoint { x = contact.x, z = contact.z }, 35);
                if (!observedContactRings.TryGetValue(contact.unit_id, out LineRenderer ring))
                {
                    ring = CreateLine("Observed_" + contact.unit_id, fivepointMarkers.transform, boundary, 5, color);
                    observedContactRings.Add(contact.unit_id, ring);
                }
                ring.gameObject.SetActive(true); ring.SetPositions(boundary);
                ring.startColor = color; ring.endColor = color; ring.sharedMaterial.color = color;
            }
        }

        /// <summary>逐点采样占点边界高度，使圆圈沿地形表面连续显示。</summary>
        /// <param name="point">占点中心及其稳定身份。</param>
        /// <param name="radius">显示半径，单位为米，不作为后端判定范围。</param>
        /// <returns>包含重复首尾顶点的闭合边界。</returns>
        private static Vector3[] CaptureBoundary(SandboxMapPoint point, float radius)
        {
            var boundary = new Vector3[97];
            for (int index = 0; index < boundary.Length; index++)
            {
                float angle = index * Mathf.PI * 2 / (boundary.Length - 1);
                boundary[index] = Surface(point.x + Mathf.Cos(angle) * radius, point.z + Mathf.Sin(angle) * radius) + Vector3.up * 6;
            }
            return boundary;
        }

        /// <summary>从后端共用的地图定义标注双方兵营部署范围，不另建一套坐标边界。</summary>
        /// <param name="definition">包含双方部署矩形的当前地图定义。</param>
        private void BuildDeploymentMarkers(SandboxMapData definition)
        {
            deploymentMarkers = NewGroup("DeploymentMarkers");
            for (int index = 0; index < definition.deploymentZones.Length; index++)
            {
                SandboxDeploymentZone zone = definition.deploymentZones[index];
                bool redSide = zone.side == "red";
                Color color = redSide ? new Color(0.95f, 0.36f, 0.25f) : new Color(0.28f, 0.65f, 0.96f);
                Vector3[] boundary = DeploymentBoundary(zone);
                CreateLine(zone.id + "Outline", deploymentMarkers.transform, boundary, 24, new Color(0.1f, 0.13f, 0.13f));
                LineRenderer border = CreateLine(zone.id + "Border", deploymentMarkers.transform, boundary, 12, color);
                border.sharedMaterial.EnableKeyword("_EMISSION");
                border.sharedMaterial.SetColor("_EmissionColor", color * 0.5f);
                border.sortingOrder = 1;
                BuildDeploymentFill(zone, color);
                mapPoints[mapPoints.Length - definition.deploymentZones.Length + index] = new SandboxMapPoint
                {
                    id = zone.id + "_LABEL",
                    name = (redSide ? "红方" : "蓝方") + "兵营部署区\n" + (zone.maxX - zone.minX).ToString("0")
                        + " × " + (zone.maxZ - zone.minZ).ToString("0") + " m",
                    kind = redSide ? "deployment_red" : "deployment_blue",
                    x = (zone.minX + zone.maxX) / 2,
                    z = (zone.minZ + zone.maxZ) / 2
                };
            }
        }

        /// <summary>沿矩形四边逐段贴地采样，使范围线随真实显示地形起伏。</summary>
        /// <param name="zone">地图已有的部署矩形。</param>
        /// <returns>按顺序闭合的边界顶点，不参与业务碰撞。</returns>
        private static Vector3[] DeploymentBoundary(SandboxDeploymentZone zone)
        {
            var corners = new[]
            {
                new Vector2(zone.minX, zone.minZ), new Vector2(zone.maxX, zone.minZ),
                new Vector2(zone.maxX, zone.maxZ), new Vector2(zone.minX, zone.maxZ)
            };
            var boundary = new List<Vector3>();
            for (int side = 0; side < corners.Length; side++)
            {
                Vector2 start = corners[side];
                Vector2 end = corners[(side + 1) % corners.Length];
                int segments = Mathf.CeilToInt(Vector2.Distance(start, end) / 50);
                for (int segment = 0; segment < segments; segment++)
                {
                    Vector2 position = Vector2.Lerp(start, end, (float)segment / segments);
                    boundary.Add(Surface(position.x, position.y) + Vector3.up * 9);
                }
            }
            boundary.Add(boundary[0]);
            return boundary.ToArray();
        }

        /// <summary>使用已有透明材质绘制贴地浅色填充，不为部署区增加碰撞或通行规则。</summary>
        /// <param name="zone">与后端共用的部署矩形。</param>
        /// <param name="color">对应阵营的基础颜色。</param>
        private void BuildDeploymentFill(SandboxDeploymentZone zone, Color color)
        {
            int columns = Mathf.CeilToInt((zone.maxX - zone.minX) / 50);
            int rows = Mathf.CeilToInt((zone.maxZ - zone.minZ) / 50);
            var vertices = new Vector3[(columns + 1) * (rows + 1)];
            var triangles = new int[columns * rows * 6];
            for (int row = 0; row <= rows; row++)
            {
                for (int column = 0; column <= columns; column++)
                {
                    float positionX = Mathf.Lerp(zone.minX, zone.maxX, (float)column / columns);
                    float positionZ = Mathf.Lerp(zone.minZ, zone.maxZ, (float)row / rows);
                    vertices[row * (columns + 1) + column] = Surface(positionX, positionZ) + Vector3.up * 2;
                    if (row == rows || column == columns) continue;
                    int lowerLeft = row * (columns + 1) + column;
                    int upperLeft = lowerLeft + columns + 1;
                    int offset = (row * columns + column) * 6;
                    triangles[offset] = lowerLeft; triangles[offset + 1] = upperLeft; triangles[offset + 2] = upperLeft + 1;
                    triangles[offset + 3] = lowerLeft; triangles[offset + 4] = upperLeft + 1; triangles[offset + 5] = lowerLeft + 1;
                }
            }
            var mesh = new Mesh { name = zone.id + "Fill", vertices = vertices, triangles = triangles };
            mesh.RecalculateNormals();
            mesh.RecalculateBounds();
            ownedMeshes.Add(mesh);
            Material template = Resources.Load<Material>("Sandbox/Cloud");
            Material material = template != null ? new Material(template) : SandboxCloudLayer.CreateCloudMaterial();
            material.name = zone.id + "FillMaterial";
            material.SetColor("_BaseColor", new Color(color.r, color.g, color.b, 0.16f));
            ownedMaterials.Add(material);
            var fill = new GameObject(zone.id + "Fill");
            fill.transform.SetParent(deploymentMarkers.transform, false);
            fill.AddComponent<MeshFilter>().sharedMesh = mesh;
            MeshRenderer renderer = fill.AddComponent<MeshRenderer>();
            renderer.sharedMaterial = material;
            renderer.shadowCastingMode = ShadowCastingMode.Off;
            renderer.receiveShadows = false;
        }

        /// <summary>将演示平面坐标映射至三维地形表面。</summary>
        /// <param name="positionX">横向业务坐标。</param>
        /// <param name="positionZ">纵向业务坐标。</param>
        /// <returns>仅用于显示的三维位置。</returns>
        public static Vector3 Surface(float positionX, float positionZ) =>
            new Vector3(positionX, SandboxMapFactory.SampleRoadSurfaceHeight(Definition, positionX, positionZ), positionZ);

        /// <summary>从地图点击射线查找最近的桥面交点。</summary>
        /// <param name="ray">从相机穿过鼠标位置的射线。</param>
        /// <param name="point">有效桥面交点。</param>
        /// <returns>射线落在桥面实际宽度内时为真。</returns>
        public static bool TryBridgeDeckHit(Ray ray, out Vector3 point)
        {
            var definition = Definition;
            float nearest = float.PositiveInfinity;
            Vector3 nearestPoint = default;
            foreach (var road in definition.roads)
            {
                if (!road.isBridge) continue;
                var start = Array.Find(definition.nodes, node => node.id == road.startId);
                var end = Array.Find(definition.nodes, node => node.id == road.endId);
                TestDeck(new Vector2(start.x, start.z), new Vector2(end.x, end.z), road.width, road.surfaceHeight, road.surfaceHeight);
            }
            foreach (SandboxMapFactory.ShortBridge bridge in SandboxMapFactory.GetShortBridges(definition))
                TestDeck(bridge.Start, bridge.End, bridge.Width, bridge.Height, bridge.EndHeight);
            point = nearestPoint;
            return !float.IsPositiveInfinity(nearest);

            void TestDeck(Vector2 start, Vector2 end, float width, float height, float endHeight)
            {
                Vector2 direction = end - start;
                Vector2 gradient = direction * ((endHeight - height) / direction.sqrMagnitude);
                var deck = new Plane(new Vector3(-gradient.x, 1f, -gradient.y), new Vector3(start.x, height, start.y));
                if (!deck.Raycast(ray, out float distance) || distance >= nearest) return;
                Vector3 hit = ray.GetPoint(distance);
                Vector2 offset = new Vector2(hit.x, hit.z) - start;
                float fraction = Vector2.Dot(offset, direction) / direction.sqrMagnitude;
                if (fraction < 0 || fraction > 1 || (offset - direction * fraction).sqrMagnitude > width * width * .25f) return;
                nearest = distance;
                nearestPoint = hit;
            }
        }

        /// <summary>返回普通地表高度，供桥面之外的地图点击采样。</summary>
        /// <param name="positionX">地图横坐标。</param>
        /// <param name="positionZ">地图纵坐标。</param>
        /// <returns>不含架空桥面的地表高度。</returns>
        public static float GroundHeight(float positionX, float positionZ) => Definition.SampleHeight(positionX, positionZ);

        /// <summary>Find the highest triangulated terrain/bridge surface under an animated model's world bounds.</summary>
        public static float HighestSurface(Bounds bounds)
        {
            float dx = Definition.width / (Definition.heightColumns - 1f);
            float dz = Definition.length / (Definition.heightRows - 1f);
            var xs = new List<float> { bounds.min.x, bounds.max.x };
            var zs = new List<float> { bounds.min.z, bounds.max.z };
            for (float x = Mathf.Ceil(bounds.min.x / dx) * dx; x < bounds.max.x; x += dx) xs.Add(x);
            for (float z = Mathf.Ceil(bounds.min.z / dz) * dz; z < bounds.max.z; z += dz) zs.Add(z);
            float height = float.NegativeInfinity;
            foreach (float x in xs) foreach (float z in zs) height = Mathf.Max(height, Surface(x, z).y);
            // A terrain triangle is planar. Its maximum inside a rectangle is at a rectangle
            // corner, a grid vertex/edge, or where its diagonal crosses the rectangle boundary.
            foreach (float x in new[] { bounds.min.x, bounds.max.x })
                for (int row = Mathf.FloorToInt(bounds.min.z / dz); row <= Mathf.FloorToInt(bounds.max.z / dz); row++)
                {
                    float z = (row + x / dx - Mathf.Floor(x / dx)) * dz;
                    if (z >= bounds.min.z && z <= bounds.max.z) height = Mathf.Max(height, Surface(x, z).y);
                }
            foreach (float z in new[] { bounds.min.z, bounds.max.z })
                for (int col = Mathf.FloorToInt(bounds.min.x / dx); col <= Mathf.FloorToInt(bounds.max.x / dx); col++)
                {
                    float x = (col + z / dz - Mathf.Floor(z / dz)) * dx;
                    if (x >= bounds.min.x && x <= bounds.max.x) height = Mathf.Max(height, Surface(x, z).y);
                }
            // Include bridge decks even when a narrow overlap falls between terrain sample points.
            foreach (SandboxMapRoad road in Definition.roads)
            {
                if (!road.isBridge) continue;
                var a = Array.Find(Definition.nodes, node => node.id == road.startId);
                var b = Array.Find(Definition.nodes, node => node.id == road.endId);
                Vector2 direction = new Vector2(b.x - a.x, b.z - a.z);
                float halfLength = direction.magnitude * .5f; direction.Normalize();
                Vector2 normal = new Vector2(-direction.y, direction.x);
                Vector2 offset = new Vector2(bounds.center.x - (a.x + b.x) * .5f, bounds.center.z - (a.z + b.z) * .5f);
                Vector2 extent = new Vector2(bounds.extents.x, bounds.extents.z);
                float half = road.width * .5f;
                if (Mathf.Abs(offset.x) <= extent.x + Mathf.Abs(direction.x) * halfLength + Mathf.Abs(normal.x) * half
                    && Mathf.Abs(offset.y) <= extent.y + Mathf.Abs(direction.y) * halfLength + Mathf.Abs(normal.y) * half
                    && Mathf.Abs(Vector2.Dot(offset, direction)) <= halfLength + extent.x * Mathf.Abs(direction.x) + extent.y * Mathf.Abs(direction.y)
                    && Mathf.Abs(Vector2.Dot(offset, normal)) <= half + extent.x * Mathf.Abs(normal.x) + extent.y * Mathf.Abs(normal.y))
                    height = Mathf.Max(height, road.surfaceHeight);
            }
            return height;
        }

        /// <summary>将保留的旧演示坐标投影到新的十二公里米制地图。</summary>
        /// <param name="positionX">原业务横坐标。</param>
        /// <param name="positionZ">原业务纵坐标。</param>
        /// <returns>实际显示地图上的平面坐标。</returns>
        private static Vector2 ProjectBusinessPosition(float positionX, float positionZ)
        {
            // 旧业务坐标范围为 120×80；按米制新地图等比例铺开，不改变存档字段。
            float mappedX = Mathf.Clamp(positionX * SandboxArmyLayout.MetersPerX, 0, Definition.width);
            float mappedZ = Mathf.Clamp(positionZ * SandboxArmyLayout.MetersPerZ, 0, Definition.length);
            return new Vector2(mappedX, mappedZ);
        }

        /// <summary>构建当前角色可见的简化三维单位。</summary>
        /// <param name="unit">已投影的单位数据。</param>
        /// <returns>可点选的单位显示组件。</returns>
        private SandboxUnitView BuildUnit(SandboxUnitData unit, bool preview = false)
        {
            var root = new GameObject(unit.id);
            root.transform.SetParent(unitRoot, false);
            var visual = new GameObject("AnimatedModel"); visual.transform.SetParent(root.transform, false);
            GameObject prefab = Resources.Load<GameObject>((unit.type == SandboxUnitType.Ground ? "Combat/" : "Army/") + DemoSandboxViewSource.ArmyKey(unit.type));
            if (prefab == null) throw new InvalidOperationException("缺少已导入军队模型，请执行军队资源生成");
            GameObject model = Instantiate(prefab, visual.transform, false);
            // Preserve baked mesh dimensions and put the lowest point on the sampled terrain.
            Bounds bounds = new Bounds(); bool first = true;
            foreach (Renderer renderer in model.GetComponentsInChildren<Renderer>())
            { if (first) { bounds = renderer.bounds; first = false; } else bounds.Encapsulate(renderer.bounds); }
            model.transform.localPosition = new Vector3(0, -bounds.min.y, 0);
            if (!preview)
            {
                var collider = root.AddComponent<BoxCollider>();
                collider.center = new Vector3(bounds.center.x, bounds.size.y / 2, bounds.center.z);
                collider.size = Vector3.Max(bounds.size, new Vector3(3, 1.8f, 3));
            }
            var view = root.AddComponent<SandboxUnitView>();
            view.Initialize(unit.id, unit.type, visual.transform, unit.side == SandboxRole.Red ? redMaterial.color : blueMaterial.color);
            if (preview)
            {
                foreach (Collider collider in root.GetComponentsInChildren<Collider>(true)) collider.enabled = false;
                return view;
            }
            var line = CreateLine("MovementRoute", unitRoot, new Vector3[0], 0.13f, new Color(0.88f, 0.77f, 0.35f));
            line.gameObject.SetActive(false); view.AttachRoute(line);
            return view;
        }

        /// <summary>从当前显示的位置复制履带模型，仅在独立显示对象上播放两点间的移动。</summary>
        /// <param name="source">当前席位已经投影的单位。</param>
        /// <param name="destination">公开测试点的位置。</param>
        /// <param name="seconds">显示动画的时长。</param>
        public SandboxUnitView CreateMovementPreview(SandboxUnitData source, Vector3 destination, float seconds)
        {
            var original = FindUnit(source.id);
            if (original == null || source.type != SandboxUnitType.Ground) return null;
            var copy = source.Copy();
            copy.id = source.id + "-preview";
            var view = BuildUnit(copy, true);
            view.PlayConfirmedTrace(new List<Vector3> { original.position, destination }, false, seconds);
            return view;
        }

        private SandboxArmyNavigation Navigation => navigation ?? (navigation = new SandboxArmyNavigation(mapRoot, Definition));
        public static Vector3 ArmyPosition(float x, float z, SandboxUnitType type)
        {
            Vector2 mapped = ProjectBusinessPosition(x, z);
            return Surface(mapped.x, mapped.y) + Vector3.up * (type == SandboxUnitType.Recon ? SandboxUnitView.ReconAltitude : SandboxUnitView.GroundClearance);
        }
        public bool CanPlace(float x, float z, SandboxUnitType type) => x >= 0 && x <= 120 && z >= 0 && z <= 80 && (type == SandboxUnitType.Recon || Navigation.IsWalkable(ArmyPosition(x, z, type)));
        public bool CanMove(string id, float x, float z, SandboxUnitType type)
        {
            Transform unit = FindUnit(id);
            return unit != null && CanPlace(x, z, type) && (type == SandboxUnitType.Recon || Navigation.FindPath(unit.position, ArmyPosition(x, z, type)) != null);
        }
        public void RelocateOnRefresh(IEnumerable<string> ids) { foreach (string id in ids) relocated.Add(id); }

        /// <summary>将十二公里地图上的选点还原为旧存档使用的业务坐标。</summary>
        /// <param name="point">地图中的米制世界位置。</param>
        /// <param name="business">还原后的 120×80 业务坐标。</param>
        /// <returns>位置有限且位于可操作范围内时返回真。</returns>
        public bool TryBusinessPosition(Vector3 point, out Vector2 business)
        {
            business = new Vector2(point.x / SandboxArmyLayout.MetersPerX, point.z / SandboxArmyLayout.MetersPerZ);
            return business.x >= 0 && business.x <= 120 && business.y >= 0 && business.y <= 80;
        }
        /// <summary>在当前地图所选单位上播放手动测试回执动画。</summary>
        /// <param name="unitId">收到回执的可见单位编号。</param>
        /// <returns>模型可播放炮口动画时为真。</returns>
        public bool PreviewReceiptAnimation(string unitId, SandboxUnitView partner) =>
            attackPlayback && unitViews.TryGetValue(unitId, out var unit) && attackPlayback.PreviewReceipt(unit.CombatActor,
                partner ? partner.CombatActor : null);

        private void LateUpdate()
        {
            Transform target = FindUnit(selectedUnit);
            selectionRing.gameObject.SetActive(target != null);
            UpdateSelectionProjection(target);
            if (target != null) selectionRing.SetPositions(Circle(Surface(target.position.x, target.position.z) + Vector3.up * 0.3f, 2.5f * SandboxUnitView.ModelScale));
            UpdateUnitRanges(target);
            if (reconPulseStep >= 0)
                visionRange.widthMultiplier = Mathf.Lerp(14f, 3f, (Time.unscaledTime - reconPulseStart) / .9f);
        }

        /// <summary>配置选中单位的视野、射程和服务范围显示。</summary>
        /// <param name="visible">是否展示范围。</param>
        /// <param name="visionMeters">视野半径，单位为地图米。</param>
        /// <param name="attackMeters">射程半径，单位为地图米。</param>
        /// <param name="serviceMeters">服务半径，单位为地图米。</param>
        /// <param name="observationStep">无人机本次观察的播放步，负值表示关闭观察脉冲。</param>
        public void SetUnitRanges(bool visible, float visionMeters, float attackMeters, float serviceMeters, int observationStep = -1)
        {
            if (observationStep != reconPulseStep)
            {
                reconPulseStep = observationStep;
                reconPulseStart = Time.unscaledTime;
                visionRange.widthMultiplier = observationStep >= 0 ? 14f : 3f;
            }
            var radii = new Vector3(visionMeters, attackMeters, serviceMeters);
            rangesDirty |= rangesVisible != visible || rangeRadii != radii;
            rangesVisible = visible;
            rangeRadii = radii;
            UpdateUnitRanges(FindUnit(selectedUnit));
        }

        /// <summary>沿当前地形绘制选中单位范围，仅在位置或属性变化时更新采样。</summary>
        /// <param name="target">当前选中单位变换。</param>
        private void UpdateUnitRanges(Transform target)
        {
            bool visible = rangesVisible && target != null;
            visionRange.gameObject.SetActive(visible && rangeRadii.x > 0);
            attackRange.gameObject.SetActive(visible && rangeRadii.y > 0);
            serviceRange.gameObject.SetActive(visible && rangeRadii.z > 0);
            if (!visible || !rangesDirty && (target.position - lastRangeCenter).sqrMagnitude < 1) return;
            var center = new SandboxMapPoint { x = target.position.x, z = target.position.z };
            if (rangeRadii.x > 0) SetRangeBoundary(visionRange, center, rangeRadii.x);
            if (rangeRadii.y > 0) SetRangeBoundary(attackRange, center, rangeRadii.y);
            if (rangeRadii.z > 0) SetRangeBoundary(serviceRange, center, rangeRadii.z);
            lastRangeCenter = target.position;
            rangesDirty = false;
        }

        /// <summary>同步范围线的顶点数量与地形采样位置。</summary>
        /// <param name="line">范围线渲染对象。</param>
        /// <param name="center">地图米制中心。</param>
        /// <param name="radius">地图米制半径。</param>
        private static void SetRangeBoundary(LineRenderer line, SandboxMapPoint center, float radius)
        {
            Vector3[] boundary = CaptureBoundary(center, radius);
            line.positionCount = boundary.Length;
            line.SetPositions(boundary);
        }

        private void UpdateSelectionProjection(Transform target)
        {
            var view = target != null ? target.GetComponent<SandboxUnitView>() : null;
            selectionProjection.gameObject.SetActive(view != null && view.IsAirborne);
            if (view == null || !view.IsAirborne) return;
            Vector3 ground = Surface(target.position.x, target.position.z) + Vector3.up * .3f;
            selectionProjection.SetPosition(0, ground);
            selectionProjection.SetPosition(1, new Vector3(ground.x, view.VisualBounds.min.y, ground.z));
        }

        /// <summary>创建归属于场景的 URP 兼容材质。</summary>
        /// <param name="name">材质名称。</param>
        /// <param name="color">基础颜色。</param>
        /// <returns>在销毁时统一释放的材质。</returns>
        private Material CreateMaterial(string name, Color color)
        {
            // 地图的持久材质已引用此着色器；URP 默认材质接口在非编辑器构建中返回空。
            Shader shader = Shader.Find("Universal Render Pipeline/Lit");
            if (shader == null) throw new InvalidOperationException("缺少已随地图打包的 URP Lit 着色器");
            var material = new Material(shader) { name = name };
            material.SetColor("_BaseColor", color);
            if (material.HasProperty("_Smoothness")) material.SetFloat("_Smoothness", 0.15f);
            ownedMaterials.Add(material);
            return material;
        }

        /// <summary>创建有名称的场景子组。</summary>
        /// <param name="name">子组名称。</param>
        /// <returns>新建子组。</returns>
        private GameObject NewGroup(string name)
        {
            var group = new GameObject(name);
            group.transform.SetParent(transform, false);
            return group;
        }

        /// <summary>创建一段具有真实世界宽度的显示线。</summary>
        /// <param name="name">线名称。</param>
        /// <param name="parent">父节点。</param>
        /// <param name="points">世界坐标。</param>
        /// <param name="width">显示宽度。</param>
        /// <param name="color">显示颜色。</param>
        /// <returns>线组件。</returns>
        private LineRenderer CreateLine(string name, Transform parent, Vector3[] points, float width, Color color)
        {
            var lineObject = new GameObject(name);
            lineObject.transform.SetParent(parent, false);
            LineRenderer line = lineObject.AddComponent<LineRenderer>();
            line.sharedMaterial = CreateMaterial(name + "Material", color);
            line.positionCount = points.Length;
            line.SetPositions(points);
            line.widthMultiplier = width;
            line.generateLightingData = true;
            line.shadowCastingMode = ShadowCastingMode.Off;
            line.receiveShadows = false;
            return line;
        }

        /// <summary>创建基本方盒形表现对象。</summary>
        private GameObject CreateBox(string name, Transform parent, Vector3 position, Vector3 scale, Material material)
            => CreatePrimitive(name, PrimitiveType.Cube, parent, position, scale, material, false);

        /// <summary>创建基本圆柱形表现对象。</summary>
        private GameObject CreateCylinder(string name, Transform parent, Vector3 position, Vector3 scale, Material material)
            => CreatePrimitive(name, PrimitiveType.Cylinder, parent, position, scale, material, false);

        /// <summary>创建使用父节点局部坐标的几何体，显示对象默认不参与规则碰撞。</summary>
        private GameObject CreatePrimitive(string name, PrimitiveType type, Transform parent, Vector3 position, Vector3 scale, Material material, bool collider)
        {
            GameObject item = GameObject.CreatePrimitive(type);
            item.name = name;
            item.transform.SetParent(parent, false);
            item.transform.localPosition = position;
            item.transform.localScale = scale;
            item.GetComponent<Renderer>().sharedMaterial = material;
            if (!collider) Destroy(item.GetComponent<Collider>());
            return item;
        }

        /// <summary>为地面选中框生成闭合圆。</summary>
        private static Vector3[] Circle(Vector3 center, float radius)
        {
            var points = new Vector3[49];
            for (int index = 0; index < points.Length; index++)
            {
                float angle = index * Mathf.PI * 2 / (points.Length - 1);
                points[index] = center + new Vector3(Mathf.Cos(angle), 0, Mathf.Sin(angle)) * radius;
            }
            return points;
        }

        /// <summary>释放运行时创建的材质和网格。</summary>
        private void OnDestroy()
        {
            foreach (Material material in ownedMaterials) Destroy(material);
            foreach (Mesh mesh in ownedMeshes) Destroy(mesh);
        }
    }
}
