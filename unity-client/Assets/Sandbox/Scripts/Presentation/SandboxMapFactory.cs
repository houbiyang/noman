using System;
using System.Collections.Generic;
using UnityEngine;
using UnityEngine.Rendering;

namespace Qiongtu.Sandbox
{
    /// <summary>从同源网格创建实际 Unity 地图，不依赖外部模型导入插件。</summary>
    public static class SandboxMapFactory
    {
        public const string ResourceRoot = "Maps/QinglanValley/";
        internal const float ShortBridgeApproach = 100f;
        private const string RoadConnectionsName = "RoadConnections";
        private static RoadAccess roadAccess;
        private static ShortBridge[] shortBridges;
        private static SandboxMapData gradingSurface;

        [Serializable]
        private sealed class RoadAccess
        {
            public string mapId;
            public RoadConnection[] connections;
            public RoadDetour[] detours;
            public RoadCrossing[] crossings;
            public RoadGrade[] grading;
        }

        [Serializable]
        private sealed class RoadConnection
        {
            public string id, startId;
            public float x, z, width;
        }

        [Serializable]
        private sealed class RoadDetour
        {
            public string edgeId;
            public float width;
            public RoadPoint[] points;
        }

        [Serializable]
        private sealed class RoadPoint
        {
            public float x, z;
        }

        [Serializable]
        private sealed class RoadCrossing
        {
            public string id, roadId;
            public RoadPoint start, end;
            public float width, height, endHeight;
        }

        [Serializable]
        private sealed class RoadGrade
        {
            public float x, z, offset;
        }

        internal readonly struct ShortBridge
        {
            public readonly string RoadId;
            public readonly Vector2 Start, End, Axis, Normal;
            public readonly float Width, Length, Height, EndHeight;

            public ShortBridge(string roadId, Vector2 start, Vector2 end, float width, float height, float endHeight)
            {
                RoadId = roadId;
                Start = start;
                End = end;
                Width = width;
                Length = Vector2.Distance(start, end);
                Axis = (end - start) / Length;
                Normal = new Vector2(-Axis.y, Axis.x);
                Height = height;
                EndHeight = endHeight;
            }
        }

        private readonly struct RoadTrim
        {
            public readonly Vector2 Start, Axis, Normal;
            public readonly float First, Last, HalfWidth;

            public RoadTrim(Vector2 start, Vector2 axis, float first, float last, float halfWidth)
            {
                Start = start;
                Axis = axis;
                Normal = new Vector2(-axis.y, axis.x);
                First = first;
                Last = last;
                HalfWidth = halfWidth;
            }
        }

        /// <summary>读取并校验固定地图定义。</summary>
        /// <returns>可供显示高度和标记共同使用的布局。</returns>
        public static SandboxMapData LoadDefinition()
        {
            TextAsset asset = Resources.Load<TextAsset>(ResourceRoot + "map-definition");
            if (asset == null) throw new InvalidOperationException("缺少策略地图定义，请先用 Blender 运行 Tools/build_strategic_map.py");
            SandboxMapData definition = JsonUtility.FromJson<SandboxMapData>(asset.text);
            string error = definition == null ? "地图定义不能解析" : definition.Validate();
            if (error.Length > 0) throw new InvalidOperationException(error);
            return definition;
        }

        /// <summary>按布局版本读取可复用的静态网格。</summary>
        /// <param name="definition">当前布局。</param>
        /// <returns>已验证的网格分块。</returns>
        public static SandboxMapGeometryData LoadGeometry(SandboxMapData definition)
        {
            TextAsset asset = Resources.Load<TextAsset>(ResourceRoot + "map-geometry");
            if (asset == null) throw new InvalidOperationException("缺少青岚河谷网格资源");
            SandboxMapGeometryData geometry = JsonUtility.FromJson<SandboxMapGeometryData>(asset.text);
            string error = geometry == null ? "地图网格不能解析" : geometry.Validate(definition);
            if (error.Length > 0) throw new InvalidOperationException(error);
            return geometry;
        }

        /// <summary>创建公开静态地图，编辑器可将网格和材质持久化。</summary>
        /// <param name="definition">布局及颜色定义。</param>
        /// <param name="geometry">同版本网格。</param>
        /// <param name="meshes">记录新建网格以便持久化或释放。</param>
        /// <param name="materials">记录新建材质以便持久化或释放。</param>
        /// <returns>具有版本标记的实际场景对象。</returns>
        public static GameObject Build(SandboxMapData definition, SandboxMapGeometryData geometry, List<Mesh> meshes, List<Material> materials)
        {
            string error = geometry.Validate(definition);
            if (error.Length > 0) throw new InvalidOperationException(error);
            var root = new GameObject("QinglanValleyMap");
            SandboxMapAnchor anchor = root.AddComponent<SandboxMapAnchor>();
            anchor.mapId = definition.mapId;
            anchor.contentHash = definition.contentHash;
            var palette = new Dictionary<string, Material>();
            Shader shader = Shader.Find("Universal Render Pipeline/Lit");
            if (shader == null) throw new InvalidOperationException("未找到本工程 URP Lit 着色器");
            foreach (SandboxMapMaterial color in definition.materials)
            {
                Material material = SandboxBattlefieldMaterials.Create(color.id, shader, new Color(color.red, color.green, color.blue));
                palette.Add(color.id, material);
                materials.Add(material);
            }
            var groups = new Dictionary<string, Transform>();
            Dictionary<Vector3, Vector3> surfaceNormals = BuildSurfaceNormals(geometry);
            foreach (SandboxMapMeshData part in geometry.parts)
            {
                if (!groups.TryGetValue(part.layer, out Transform group))
                {
                    var groupObject = new GameObject(part.layer);
                    groupObject.transform.SetParent(root.transform, false);
                    group = groupObject.transform;
                    groups.Add(part.layer, group);
                }
                var vertices = new Vector3[part.vertices.Length / 3];
                for (int index = 0; index < vertices.Length; index++)
                    vertices[index] = new Vector3(part.vertices[index * 3], part.vertices[index * 3 + 1], part.vertices[index * 3 + 2]);
                var mesh = new Mesh { name = part.name, vertices = vertices, triangles = part.triangles };
                if (vertices.Length > 65535) throw new InvalidOperationException("地图分块超过当前索引范围");
                mesh.RecalculateNormals();
                if (SmoothSurface(part.layer))
                {
                    var normals = new Vector3[vertices.Length];
                    for (int index = 0; index < vertices.Length; index++) normals[index] = surfaceNormals[vertices[index]].normalized;
                    mesh.normals = normals;
                }
                mesh.uv = BuildSurfaceUv(vertices, mesh.normals);
                mesh.RecalculateTangents();
                mesh.RecalculateBounds();
                meshes.Add(mesh);
                var instance = new GameObject(part.name);
                instance.transform.SetParent(group, false);
                instance.AddComponent<MeshFilter>().sharedMesh = mesh;
                MeshRenderer renderer = instance.AddComponent<MeshRenderer>();
                renderer.sharedMaterial = palette[part.material];
                // 贴地薄片接收建筑阴影，但不作为悬空实体向地面投下黑边。
                bool surfaceOverlay = part.layer == "grid" || part.layer == "water" || part.layer == "routes" || part.layer == "farmland"
                    || part.layer == "ditches" || part.layer == "riverbanks" || part.layer == "damage" || part.layer == "ponds";
                renderer.shadowCastingMode = surfaceOverlay ? ShadowCastingMode.Off : ShadowCastingMode.On;
                if (part.layer == "terrain") instance.AddComponent<MeshCollider>().sharedMesh = mesh;
            }
            // 十二公里地图已从 Blender 同源模型按空间合批，不再重复实例化相同建筑。
            if (!definition.buildingsBaked) BuildBuildings(definition, root.transform, groups, shader, materials);
            return root;
        }

        /// <summary>共享同版地图的短桥位置，供显示、点击和本地移动使用。</summary>
        internal static ShortBridge[] GetShortBridges(SandboxMapData definition)
        {
            if (roadAccess != null && roadAccess.mapId == definition.mapId) return shortBridges;
            TextAsset asset = Resources.Load<TextAsset>(ResourceRoot + "road-access");
            RoadAccess access = asset == null ? null : JsonUtility.FromJson<RoadAccess>(asset.text);
            if (access == null || access.mapId != definition.mapId || access.connections == null)
                throw new InvalidOperationException("设施道路接入缺失或与底图不匹配");
            var spans = new List<ShortBridge>();
            foreach (RoadCrossing crossing in access.crossings ?? Array.Empty<RoadCrossing>())
            {
                if (crossing == null || crossing.start == null || crossing.end == null || string.IsNullOrEmpty(crossing.roadId)
                    || !(crossing.width >= 10 && crossing.width <= 32 && crossing.height > 0 && crossing.height < Mathf.Infinity))
                    throw new InvalidOperationException("短桥位置或高程无效");
                var start = new Vector2(crossing.start.x, crossing.start.z);
                var end = new Vector2(crossing.end.x, crossing.end.z);
                float endHeight = crossing.endHeight == 0 ? crossing.height : crossing.endHeight;
                if (start == end || !InBounds(start) || !InBounds(end) || !(endHeight > 0)
                    || !(Mathf.Abs(endHeight - crossing.height) <= Vector2.Distance(start, end) * .18f))
                    throw new InvalidOperationException("短桥跨度无效：" + crossing.id);
                spans.Add(new ShortBridge(crossing.roadId, start, end, crossing.width, crossing.height, endHeight));
            }
            shortBridges = spans.ToArray();
            RoadGrade[] grades = access.grading ?? Array.Empty<RoadGrade>();
            gradingSurface = grades.Length == 0 ? null : BuildGradingSurface(definition, grades);
            roadAccess = access;
            return shortBridges;

            bool InBounds(Vector2 point) => point.x > 0 && point.x < definition.width && point.y > 0 && point.y < definition.length;
        }

        /// <summary>用原地图网格插值道路接坡，底图高度和建筑坐标仍保留。</summary>
        private static SandboxMapData BuildGradingSurface(SandboxMapData definition, RoadGrade[] grades)
        {
            var surface = new SandboxMapData
            {
                width = definition.width, length = definition.length,
                heightColumns = definition.heightColumns, heightRows = definition.heightRows,
                heights = new float[definition.heights.Length]
            };
            float stepX = definition.width / (definition.heightColumns - 1);
            float stepZ = definition.length / (definition.heightRows - 1);
            var occupied = new HashSet<int>();
            foreach (RoadGrade grade in grades)
            {
                if (grade == null || !(grade.x > 0 && grade.x < definition.width && grade.z > 0 && grade.z < definition.length)
                    || !(Mathf.Abs(grade.offset) <= 18))
                    throw new InvalidOperationException("道路接坡高度顶点无效");
                int column = Mathf.RoundToInt(grade.x / stepX);
                int row = Mathf.RoundToInt(grade.z / stepZ);
                int index = row * definition.heightColumns + column;
                if (Mathf.Abs(grade.x - column * stepX) > .001f || Mathf.Abs(grade.z - row * stepZ) > .001f || !occupied.Add(index))
                    throw new InvalidOperationException("道路接坡高度顶点重复或超出高度网格");
                surface.heights[index] = grade.offset;
            }
            return surface;
        }

        /// <summary>把局部高度变化同步到地形和铺装网格，不改变设施坐标。</summary>
        internal static void ApplyRoadGrading(SandboxMapData definition, Transform map, List<Mesh> meshes)
        {
            if (map.Find("routes/" + RoadConnectionsName) != null) return;
            ShortBridge[] spans = GetShortBridges(definition);
            if (gradingSurface == null && !Array.Exists(spans, span => span.Height != span.EndHeight)) return;
            foreach (string layer in new[] { "terrain", "routes", "grid", "farmland", "scrub" })
            {
                Transform group = map.Find(layer);
                if (group == null) continue;
                foreach (MeshFilter filter in group.GetComponentsInChildren<MeshFilter>(true))
                {
                    Mesh source = filter.sharedMesh;
                    Vector3[] vertices = source.vertices;
                    bool modified = false;
                    for (int index = 0; index < vertices.Length; index++)
                    {
                        Vector3 vertex = vertices[index];
                        float offset = gradingSurface?.SampleHeight(vertex.x, vertex.z) ?? 0;
                        if (layer == "terrain")
                        {
                            // 只在倾斜接坡低于原地形时挖开路基，短桥下的河谷和低处仍保留。
                            var point = new Vector2(vertex.x, vertex.z);
                            foreach (ShortBridge span in spans)
                            {
                                if (span.Height == span.EndHeight || !TrySampleBridge(span, point, vertex.y, out float deck)) continue;
                                offset = Mathf.Min(offset, deck - vertex.y);
                            }
                        }
                        if (offset == 0) continue;
                        vertices[index].y += offset;
                        modified = true;
                    }
                    if (!modified) continue;
                    Mesh mesh = UnityEngine.Object.Instantiate(source);
                    mesh.name = source.name;
                    mesh.vertices = vertices;
                    mesh.RecalculateNormals();
                    mesh.RecalculateTangents();
                    mesh.RecalculateBounds();
                    filter.sharedMesh = mesh;
                    if (filter.TryGetComponent<MeshCollider>(out var collider)) collider.sharedMesh = mesh;
                    meshes.Add(mesh);
                }
            }
        }

        /// <summary>采样短桥有限桥面及接坡，和既有三座桥共用单位显示入口。</summary>
        internal static float SampleRoadSurfaceHeight(SandboxMapData definition, float positionX, float positionZ)
        {
            float height = definition.SampleSurfaceHeight(positionX, positionZ);
            var point = new Vector2(positionX, positionZ);
            foreach (ShortBridge span in GetShortBridges(definition))
                if (TrySampleBridge(span, point, height, out float deck)) return deck;
            return height + (gradingSurface?.SampleHeight(positionX, positionZ) ?? 0);
        }

        /// <summary>在有限桥宽和两侧接坡范围内计算地表连续高程。</summary>
        private static bool TrySampleBridge(ShortBridge span, Vector2 point, float ground, out float height)
        {
            Vector2 offset = point - span.Start;
            float along = Vector2.Dot(offset, span.Axis);
            float across = Mathf.Abs(Vector2.Dot(offset, span.Normal));
            float runout = Mathf.Max(Mathf.Max(-along, along - span.Length), Mathf.Max(across - span.Width / 2, 0));
            float deck = Mathf.Lerp(span.Height, span.EndHeight, along / span.Length);
            height = Mathf.Lerp(ground, deck, 1 - runout / ShortBridgeApproach);
            return runout < ShortBridgeApproach;
        }

        /// <summary>用现有沥青材质绘制道路接缝、场坪接入和局部改线。</summary>
        /// <param name="definition">当前地图的路网及地表高程。</param>
        /// <param name="routes">现有道路图层，接入路面随该图层显示和隐藏。</param>
        /// <param name="meshes">记录新建网格以便释放。</param>
        public static void AddRoadConnections(SandboxMapData definition, Transform routes, List<Mesh> meshes)
        {
            if (routes.Find(RoadConnectionsName) != null) return;
            ShortBridge[] bridges = GetShortBridges(definition);
            RoadAccess access = roadAccess;

            var positions = new Dictionary<string, Vector2>();
            foreach (SandboxMapPoint node in definition.nodes)
                positions.Add(node.id, new Vector2(node.x, node.z));
            var widths = new Dictionary<string, float>();
            var originalRoadWidths = new Dictionary<string, float>();
            var bridgeNodes = new HashSet<string>();
            foreach (SandboxMapRoad road in definition.roads)
            {
                originalRoadWidths.Add(road.id, road.width);
                RegisterWidth(road.startId, road.width);
                RegisterWidth(road.endId, road.width);
                if (!road.isBridge) continue;
                bridgeNodes.Add(road.startId);
                bridgeNodes.Add(road.endId);
            }

            var vertices = new List<Vector3>();
            var triangles = new List<int>();
            var apronNodes = new HashSet<string>();
            foreach (RoadConnection connection in access.connections)
            {
                if (connection == null || string.IsNullOrEmpty(connection.id) || positions.ContainsKey(connection.id)
                    || string.IsNullOrEmpty(connection.startId) || !positions.TryGetValue(connection.startId, out Vector2 start)
                    || !(connection.x > 0 && connection.x < definition.width && connection.z > 0 && connection.z < definition.length)
                    || !(connection.width >= 10 && connection.width < Mathf.Infinity))
                    throw new InvalidOperationException("场坪道路接入坐标、宽度或节点无效");
                var end = new Vector2(connection.x, connection.z);
                positions.Add(connection.id, end);
                apronNodes.Add(connection.id);
                RegisterWidth(connection.startId, connection.width);
                RegisterWidth(connection.id, connection.width);

                AddStrip(start, end, connection.width, true);
            }
            foreach (KeyValuePair<string, float> junction in widths)
            {
                if (bridgeNodes.Contains(junction.Key)) continue;
                float apronBlend = apronNodes.Contains(junction.Key) ? 1f : 0f;
                AddTurn(positions[junction.Key], junction.Value / 2, apronBlend);
            }
            var trims = new List<RoadTrim>();
            foreach (ShortBridge crossing in bridges)
            {
                if (!originalRoadWidths.TryGetValue(crossing.RoadId, out float width))
                    throw new InvalidOperationException("短桥所属道路不存在：" + crossing.RoadId);
                Vector2 first = crossing.Start - crossing.Axis * ShortBridgeApproach;
                Vector2 last = crossing.End + crossing.Axis * ShortBridgeApproach;
                AddStrip(first, crossing.Start, crossing.Width, false);
                AddStrip(crossing.Start, crossing.End, crossing.Width, false);
                AddStrip(crossing.End, last, crossing.Width, false);
                trims.Add(new RoadTrim(first, crossing.Axis, 0, crossing.Length + ShortBridgeApproach * 2, width / 2));
            }
            foreach (RoadDetour detour in access.detours ?? Array.Empty<RoadDetour>())
            {
                if (detour == null || string.IsNullOrEmpty(detour.edgeId) || detour.points == null || detour.points.Length < 3
                    || !(detour.width >= 10 && detour.width <= 32)
                    || !originalRoadWidths.TryGetValue(detour.edgeId.Split(':')[0], out float originalWidth))
                    throw new InvalidOperationException("局部改线道路配置无效");
                var path = new Vector2[detour.points.Length];
                for (int index = 0; index < path.Length; index++)
                {
                    RoadPoint point = detour.points[index];
                    if (point == null || !(point.x > 0 && point.x < definition.width && point.z > 0 && point.z < definition.length))
                        throw new InvalidOperationException("局部改线坐标超出地图：" + detour.edgeId);
                    path[index] = new Vector2(point.x, point.z);
                    AddTurn(path[index], detour.width / 2, 0);
                    if (index > 0) AddStrip(path[index - 1], path[index], detour.width, false);
                }
                Vector2 start = path[0];
                Vector2 axis = (path[path.Length - 1] - start).normalized;
                var normal = new Vector2(-axis.y, axis.x);
                float originalLength = Vector2.Distance(start, path[path.Length - 1]);
                for (int index = 1; index < path.Length; index++)
                {
                    Vector2 first = path[index - 1] - start;
                    Vector2 last = path[index] - start;
                    if (Mathf.Max(Mathf.Abs(Vector2.Dot(first, normal)), Mathf.Abs(Vector2.Dot(last, normal))) < 2) continue;
                    float firstDistance = Vector2.Dot(first, axis);
                    float lastDistance = Vector2.Dot(last, axis);
                    trims.Add(new RoadTrim(start, axis, Mathf.Max(0, Mathf.Min(firstDistance, lastDistance)),
                        Mathf.Min(originalLength, Mathf.Max(firstDistance, lastDistance)), originalWidth / 2));
                }
            }
            TrimSupersededRoads(routes, trims, meshes);

            Material asphalt = null;
            foreach (MeshRenderer renderer in routes.GetComponentsInChildren<MeshRenderer>(true))
            {
                if (!renderer.name.StartsWith("routes_Asphalt_", StringComparison.Ordinal)) continue;
                asphalt = renderer.sharedMaterial;
                break;
            }
            if (asphalt == null) throw new InvalidOperationException("道路图层缺少沥青材质");
            var mesh = new Mesh { name = RoadConnectionsName };
            mesh.SetVertices(vertices);
            mesh.SetTriangles(triangles, 0);
            mesh.RecalculateNormals();
            mesh.uv = BuildSurfaceUv(mesh.vertices, mesh.normals);
            mesh.RecalculateTangents();
            meshes.Add(mesh);
            var instance = new GameObject(RoadConnectionsName);
            instance.transform.SetParent(routes, false);
            instance.AddComponent<MeshFilter>().sharedMesh = mesh;
            MeshRenderer surface = instance.AddComponent<MeshRenderer>();
            surface.sharedMaterial = asphalt;
            surface.shadowCastingMode = ShadowCastingMode.Off;

            void RegisterWidth(string identity, float width)
            {
                widths[identity] = widths.TryGetValue(identity, out float previous) ? Mathf.Min(previous, width) : width;
            }

            void AddStrip(Vector2 start, Vector2 end, float width, bool connectsToApron)
            {
                Vector2 direction = end - start;
                if (direction.sqrMagnitude <= 0) throw new InvalidOperationException("道路接入长度无效");
                Vector2 normal = new Vector2(-direction.y, direction.x).normalized * (width / 2);
                int count = Mathf.CeilToInt(direction.magnitude / 5);
                for (int index = 0; index < count; index++)
                {
                    float firstRatio = (float)index / count;
                    float lastRatio = (float)(index + 1) / count;
                    Vector2 first = Vector2.Lerp(start, end, firstRatio);
                    Vector2 last = Vector2.Lerp(start, end, lastRatio);
                    AddQuad(first - normal, first + normal, last + normal, last - normal,
                        connectsToApron ? firstRatio : 0, connectsToApron ? lastRatio : 0);
                }
            }

            void AddTurn(Vector2 center, float halfWidth, float apronBlend)
            {
                var corner = new Vector2(halfWidth, halfWidth);
                var opposite = new Vector2(-halfWidth, halfWidth);
                AddQuad(center - corner, center + opposite, center + corner, center - opposite, apronBlend, apronBlend);
            }

            void AddQuad(Vector2 first, Vector2 second, Vector2 third, Vector2 fourth, float firstBlend, float lastBlend)
            {
                int offset = vertices.Count;
                AddVertex(first, firstBlend);
                AddVertex(second, firstBlend);
                AddVertex(third, lastBlend);
                AddVertex(fourth, lastBlend);
                triangles.Add(offset);
                triangles.Add(offset + 1);
                triangles.Add(offset + 2);
                triangles.Add(offset);
                triangles.Add(offset + 2);
                triangles.Add(offset + 3);
            }

            void AddVertex(Vector2 point, float apronBlend)
            {
                // 接入路面从干道路高过渡到场坪高度，重叠区保留少量绘制偏移。
                float groundHeight = SampleRoadSurfaceHeight(definition, point.x, point.y);
                float height = Mathf.Lerp(Mathf.Max(20, groundHeight) + .36f, groundHeight + .16f, apronBlend);
                vertices.Add(new Vector3(point.x, height, point.y));
            }
        }

        /// <summary>清掉改线后不再使用的旧铺面和标线，交叉道路仍保留原网格。</summary>
        private static void TrimSupersededRoads(Transform routes, List<RoadTrim> trims, List<Mesh> meshes)
        {
            if (trims.Count == 0) return;
            foreach (MeshFilter filter in routes.GetComponentsInChildren<MeshFilter>(true))
            {
                bool marking = filter.name.StartsWith("routes_Marking_", StringComparison.Ordinal);
                if (!marking && !filter.name.StartsWith("routes_Asphalt_", StringComparison.Ordinal)) continue;
                Mesh original = filter.sharedMesh;
                Vector3[] vertices = original.vertices;
                int[] triangles = original.triangles;
                var remaining = new List<int>(triangles.Length);
                for (int index = 0; index < triangles.Length; index += 3)
                {
                    Vector3 firstVertex = vertices[triangles[index]];
                    Vector3 secondVertex = vertices[triangles[index + 1]];
                    Vector3 lastVertex = vertices[triangles[index + 2]];
                    var first = new Vector2(firstVertex.x, firstVertex.z);
                    var second = new Vector2(secondVertex.x, secondVertex.z);
                    var last = new Vector2(lastVertex.x, lastVertex.z);
                    if (IsReplaced(first, second, last, marking)) continue;
                    remaining.Add(triangles[index]);
                    remaining.Add(triangles[index + 1]);
                    remaining.Add(triangles[index + 2]);
                }
                if (remaining.Count == triangles.Length) continue;
                Mesh visible = UnityEngine.Object.Instantiate(original);
                visible.name = original.name;
                visible.SetTriangles(remaining, 0);
                filter.sharedMesh = visible;
                meshes.Add(visible);
            }

            bool IsReplaced(Vector2 first, Vector2 second, Vector2 last, bool marking)
            {
                Vector2 center = (first + second + last) / 3;
                foreach (RoadTrim trim in trims)
                {
                    Vector2 offset = center - trim.Start;
                    float along = Vector2.Dot(offset, trim.Axis);
                    if (along <= trim.First || along >= trim.Last || Mathf.Abs(Vector2.Dot(offset, trim.Normal)) > trim.HalfWidth) continue;
                    float halfWidth = marking ? .09f : trim.HalfWidth;
                    if (OnRoadEdge(first, trim, halfWidth) && OnRoadEdge(second, trim, halfWidth) && OnRoadEdge(last, trim, halfWidth))
                        return true;
                }
                return false;
            }

            bool OnRoadEdge(Vector2 point, RoadTrim trim, float halfWidth) =>
                Mathf.Abs(Mathf.Abs(Vector2.Dot(point - trim.Start, trim.Normal)) - halfWidth) < .06f;
        }

        /// <summary>为同位置地表顶点汇总法线，消除网格分块和三角形造成的硬折痕。</summary>
        /// <param name="geometry">地图网格数据。</param>
        /// <returns>位置到面积加权法线的映射。</returns>
        private static Dictionary<Vector3, Vector3> BuildSurfaceNormals(SandboxMapGeometryData geometry)
        {
            var result = new Dictionary<Vector3, Vector3>();
            foreach (SandboxMapMeshData part in geometry.parts)
            {
                if (!SmoothSurface(part.layer)) continue;
                for (int triangle = 0; triangle < part.triangles.Length; triangle += 3)
                {
                    var positions = new Vector3[3];
                    for (int corner = 0; corner < 3; corner++)
                    {
                        int offset = part.triangles[triangle + corner] * 3;
                        positions[corner] = new Vector3(part.vertices[offset], part.vertices[offset + 1], part.vertices[offset + 2]);
                    }
                    Vector3 normal = Vector3.Cross(positions[1] - positions[0], positions[2] - positions[0]);
                    foreach (Vector3 position in positions)
                    {
                        result.TryGetValue(position, out Vector3 previous);
                        result[position] = previous + normal;
                    }
                }
            }
            return result;
        }

        /// <summary>确认需要跨面平滑的自然表面。</summary>
        /// <param name="layer">地图图层。</param>
        /// <returns>地形、远景和树冠需要平滑。</returns>
        private static bool SmoothSurface(string layer) => layer == "terrain" || layer == "landscape" || layer == "environment";

        /// <summary>按主法线方向生成米制平铺 UV，垂直墙面不使用地面投影。</summary>
        /// <param name="vertices">场景单位顶点。</param>
        /// <param name="normals">每顶点法线。</param>
        /// <returns>供底色和法线共用的 UV。</returns>
        private static Vector2[] BuildSurfaceUv(Vector3[] vertices, Vector3[] normals)
        {
            var coordinates = new Vector2[vertices.Length];
            for (int index = 0; index < vertices.Length; index++)
            {
                Vector3 vertex = vertices[index];
                Vector3 normal = normals[index];
                coordinates[index] = Mathf.Abs(normal.y) > 0.6f ? new Vector2(vertex.x, vertex.z) / 5
                    : Mathf.Abs(normal.z) > Mathf.Abs(normal.x) ? new Vector2(vertex.x, vertex.y) / 3 : new Vector2(vertex.z, vertex.y) / 3;
            }
            return coordinates;
        }

        /// <summary>放置共享 Blender 模型，并用工程表面材质替换导入器默认材质。</summary>
        /// <param name="definition">与地表共用坐标的建筑布局。</param>
        /// <param name="root">地图根节点。</param>
        /// <param name="groups">已有图层节点。</param>
        /// <param name="shader">URP 着色器。</param>
        /// <param name="materials">记录新建共享材质。</param>
        private static void BuildBuildings(SandboxMapData definition, Transform root, Dictionary<string, Transform> groups, Shader shader, List<Material> materials)
        {
            var models = new Dictionary<string, GameObject>();
            var surfaces = new Dictionary<string, Material>();
            foreach (SandboxMapBuilding building in definition.buildings)
            {
                if (!groups.TryGetValue(building.layer, out Transform group))
                {
                    var groupObject = new GameObject(building.layer);
                    groupObject.transform.SetParent(root, false);
                    group = groupObject.transform;
                    groups.Add(building.layer, group);
                }
                if (!models.TryGetValue(building.model, out GameObject model))
                {
                    model = Resources.Load<GameObject>("Battlefield/Models/" + building.model);
                    if (model == null) throw new InvalidOperationException("缺少 Blender 建筑模型：" + building.model);
                    models.Add(building.model, model);
                }
                GameObject instance = UnityEngine.Object.Instantiate(model, group);
                instance.name = building.id + "_" + building.model;
                instance.transform.localPosition = new Vector3(building.x, building.y, building.z);
                instance.transform.localRotation = Quaternion.Euler(0, building.yaw, 0);
                instance.transform.localScale = new Vector3(building.scaleX, building.scaleY, building.scaleZ);
                foreach (MeshRenderer renderer in instance.GetComponentsInChildren<MeshRenderer>())
                {
                    Material[] replacements = renderer.sharedMaterials;
                    for (int index = 0; index < replacements.Length; index++)
                    {
                        string name = replacements[index].name;
                        if (!surfaces.TryGetValue(name, out Material surface))
                        {
                            surface = SandboxBattlefieldMaterials.Create(name, shader, Color.white);
                            surfaces.Add(name, surface);
                            materials.Add(surface);
                        }
                        replacements[index] = surface;
                    }
                    renderer.sharedMaterials = replacements;
                    renderer.shadowCastingMode = ShadowCastingMode.On;
                    renderer.receiveShadows = true;
                }
            }
        }
    }
}
