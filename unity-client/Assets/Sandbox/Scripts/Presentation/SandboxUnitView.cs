using System.Collections.Generic;
using UnityEngine;

namespace Qiongtu.Sandbox
{
    /// <summary>Selectable authored model with terrain following, heading, rotors, wheels, and arrival feedback.</summary>
    public sealed class SandboxUnitView : MonoBehaviour
    {
        public const float ModelScale = 2f;
        public const float ReconAltitude = 6f * 8f;
        public const float GroundClearance = .08f;
        public Bounds VisualBounds => visualBounds;
        private bool docked;
        public void SetDocked(bool value) { docked = value; if (CombatActor) CombatActor.SetAirborne(IsAirborne); }
        public bool IsAirborne => type == SandboxUnitType.Recon && !docked && authoritativeFlightState != "docked" && authoritativeFlightState != "landed";
        public Vector3 MapLabelPosition => new Vector3(transform.position.x, visualBounds.max.y + .8f, transform.position.z);
        private Renderer[] renderers;
        private BoxCollider pickCollider;
        private Bounds visualBounds;
        public string UnitId { get; private set; }
        public string LifeId { get; set; }
        public SandboxCombatActor CombatActor { get; private set; }
        private bool destroyed => CombatActor && CombatActor.Destroyed;
        public void SetDestroyed(bool value) { if (CombatActor) CombatActor.SetDestroyed(value); }
        private SandboxPointActor pointActor;
        private double pointActorSampledAt;
        public bool IsMoving => path.Count > 0 || pointActor?.trace?.Length > 0
            && Time.realtimeSinceStartupAsDouble - pointActorSampledAt < pointActor.trace[pointActor.trace.Length - 1].seconds;

        /// <summary>用后端短时轨迹驱动当前位置；同一快照只登记一次。</summary>
        /// <param name="actor">新的游戏位置快照，空值表示返回常规视图。</param>
        public void SetPointGameActor(SandboxPointActor actor)
        {
            if (pointActor == actor) return;
            pointActor = actor;
            pointActorSampledAt = Time.realtimeSinceStartupAsDouble;
            if (actor == null) return;
            path.Clear();
            confirmedRoute = false;
            speed = confirmedPlaybackSpeed = 0;
            initialized = true;
            transform.position = SandboxWorld.Surface(actor.x, actor.z)
                + Vector3.up * (IsAirborne ? ReconAltitude : GroundClearance);
        }

        /// <summary>沿后端已确认的路段和时间采样地图坐标。</summary>
        /// <param name="actor">服务器计算的路径快照。</param>
        /// <param name="elapsed">距服务器快照接收的播放时间。</param>
        /// <returns>当前绘制所用的平面米制坐标。</returns>
        private static Vector2 SamplePointGameTrace(SandboxPointActor actor, float elapsed)
        {
            var previous = new Vector2(actor.x, actor.z);
            if (actor.trace == null) return previous;
            float previousTime = 0;
            foreach (var leg in actor.trace)
            {
                var next = new Vector2(leg.x, leg.z);
                if (elapsed < leg.seconds)
                    return Vector2.Lerp(previous, next, (elapsed - previousTime) / (leg.seconds - previousTime));
                previous = next;
                previousTime = leg.seconds;
            }
            return previous;
        }
        public bool IsGarrisoned => garrisoned;
        private SandboxUnitType type;
        private Transform visual;
        private readonly List<Transform> rotors = new List<Transform>();
        private readonly List<Transform> wheels = new List<Transform>();
        private readonly Queue<Vector3> path = new Queue<Vector3>();
        private Vector3 destination;
        private bool initialized;
        private float phase;
        private float speed;
        private float confirmedPlaybackSpeed;
        private bool confirmedReverse;
        private bool confirmedRoute;
        private bool garrisoned;
        private string authoritativeFlightState;
        private MaterialPropertyBlock block;
        private LineRenderer route;
        private float spawnAt;
        private static readonly int BaseColor = Shader.PropertyToID("_BaseColor");

        public void Initialize(string unitId, SandboxUnitType unitType, Transform model, Color sideColor)
        {
            UnitId = unitId; type = unitType; visual = model;
            visual.localScale = Vector3.one * ModelScale;
            renderers = visual.GetComponentsInChildren<Renderer>();
            pickCollider = GetComponent<BoxCollider>();
            phase = (unitId.GetHashCode() & 65535) * 0.03f; spawnAt = Time.time;
            foreach (Transform part in visual.GetComponentsInChildren<Transform>())
            {
                if (part.name.StartsWith("RotorPivot_")) rotors.Add(part);
                if (part.name.StartsWith("WheelPivot_")) wheels.Add(part);
            }
            Transform modelRoot = visual.GetChild(0);
            CombatActor = modelRoot.GetComponent<SandboxCombatActor>() ?? modelRoot.gameObject.AddComponent<SandboxCombatActor>();
            CombatActor.Configure(sideColor, type == SandboxUnitType.Recon && !docked);
            block = new MaterialPropertyBlock(); block.SetColor(BaseColor, sideColor);
            foreach (Renderer renderer in visual.GetComponentsInChildren<Renderer>())
                if (renderer.sharedMaterial.name.StartsWith("TeamAccent")) renderer.SetPropertyBlock(block);
        }

        public bool HasPosition => initialized;
        public bool HasTarget(Vector3 next) => initialized && (destination - next).sqrMagnitude < 0.01f;

        public void SetTarget(Vector3 next, List<Vector3> waypoints = null, bool force = false)
        {
            if (!initialized)
            {
                destination = next; transform.position = next; initialized = true;
                transform.rotation = Quaternion.Euler(0, UnitId.StartsWith("R") ? 75 : -75, 0);
                UpdateVisualPose(Time.time, false, 1); return;
            }
            if (!force && (destination - next).sqrMagnitude < 0.01f) return;
            destination = next; path.Clear();
            if (waypoints != null) foreach (Vector3 point in waypoints) path.Enqueue(point);
            if (path.Count == 0) path.Enqueue(next);
        }

        public void Relocate(Vector3 position)
        {
            pointActor = null;
            confirmedPlaybackSpeed = 0; confirmedReverse = false; confirmedRoute = false;
            path.Clear(); destination = position; transform.position = position; speed = 0; initialized = true;
            UpdateVisualPose(Time.time, false, 1);
        }

        /// <summary>切换兵营待命显示；出营前隐藏模型及拾取体，避免在旧演示位置闪现。</summary>
        /// <param name="inside">是否仍在兵营内待命。</param>
        public void SetGarrisoned(bool inside)
        {
            garrisoned = inside;
            visual.gameObject.SetActive(!inside);
            if (pickCollider != null) pickCollider.enabled = !inside;
            if (inside) HideRoute();
        }

        /// <summary>使用当前播放帧的稳定起降状态，停靠无人机显示在地面。</summary>
        /// <param name="flightState">权威飞行状态；空值保留旧演示表现。</param>
        public void SetFlightState(string flightState)
        {
            authoritativeFlightState = flightState;
            if (!initialized) return;
            Vector3 position = transform.position;
            position.y = SandboxWorld.Surface(position.x, position.z).y + (IsAirborne ? ReconAltitude : GroundClearance);
            transform.position = position;
            destination.y = position.y;
            UpdateVisualPose(Time.time, IsMoving, 1);
        }

        public void HoldPosition() { path.Clear(); }

        /// <summary>播放后端已经提交的行进轨迹，不生成下一步坐标或资源变化。</summary>
        /// <param name="trace">本次提交经过的世界坐标点。</param>
        /// <param name="reverse">是否保持车头朝向播放倒车。</param>
        /// <param name="durationSeconds">本段已确认轨迹的播放秒数，旧移动默认保持原节奏。</param>
        public void PlayConfirmedTrace(List<Vector3> trace, bool reverse, float durationSeconds = .8f)
        {
            if (trace == null || trace.Count < 2) return;
            float length = 0;
            for (int index = 1; index < trace.Count; index++)
                length += Vector2.Distance(new Vector2(trace[index - 1].x, trace[index - 1].z), new Vector2(trace[index].x, trace[index].z));
            Relocate(trace[0]); confirmedReverse = reverse;
            confirmedPlaybackSpeed = Mathf.Max(Mathf.Epsilon, length / Mathf.Max(.01f, durationSeconds));
            SetTarget(trace[trace.Count - 1], trace.GetRange(1, trace.Count - 1), true);
        }

        /// <summary>显示已确认的完整路线；路线线条不参与通行判定。</summary>
        /// <param name="points">服务端米制路线转换后的显示坐标。</param>
        public void SetConfirmedRoute(List<Vector3> points)
        {
            if (route == null) return;
            confirmedRoute = true;
            route.positionCount = points.Count; route.SetPositions(points.ToArray());
        }

        public void SpawnAt(Vector3 origin, float delay)
        {
            Relocate(origin); spawnAt = Time.time + delay; visual.localScale = Vector3.zero;
            if (pickCollider != null) pickCollider.enabled = false;
        }

        private void OnDestroy() => ReleaseRoute();

        public void ReleaseRoute()
        {
            if (route == null) return;
            GameObject line = route.gameObject;
            route = null;
            line.SetActive(false);
#if UNITY_EDITOR
            if (!Application.isPlaying) { DestroyImmediate(line); return; }
#endif
            Destroy(line);
        }

        public void AttachRoute(LineRenderer line) => route = line;
        public void HideRoute() { if (route != null) route.gameObject.SetActive(false); }
        public void ShowRoute(bool selected) { if (route != null) route.gameObject.SetActive(selected && (confirmedRoute ? route.positionCount > 1 : IsMoving)); }

        private void Update()
        {
            if (garrisoned || Time.time < spawnAt) return;
            float dt = Time.deltaTime;
            bool moving = IsMoving;
            speed = confirmedPlaybackSpeed > 0 ? confirmedPlaybackSpeed : Mathf.MoveTowards(speed, moving ? (type == SandboxUnitType.Recon ? 15 : type == SandboxUnitType.Ground ? 8 : 6) : 0, dt * 12);
            float traveled = 0;
            float frameDistance = speed * dt;
            if (pointActor != null)
            {
                var position = SamplePointGameTrace(pointActor, (float)(Time.realtimeSinceStartupAsDouble - pointActorSampledAt));
                Vector3 direction = new Vector3(position.x - transform.position.x, 0, position.y - transform.position.z);
                if (direction.sqrMagnitude > .000001f)
                    transform.rotation = Quaternion.RotateTowards(transform.rotation, Quaternion.LookRotation(direction), 110 * dt);
                traveled = direction.magnitude;
                transform.position += direction;
            }
            while (path.Count > 0 && frameDistance > 0)
            {
                Vector3 target = path.Peek();
                Vector3 flat = target - transform.position; flat.y = 0;
                if (flat.sqrMagnitude > 0.02f && !confirmedReverse)
                {
                    Quaternion heading = Quaternion.LookRotation(flat);
                    transform.rotation = Quaternion.RotateTowards(transform.rotation, heading, (type == SandboxUnitType.Recon ? 200 : 110) * dt);
                }
                Vector3 before = transform.position;
                transform.position = Vector3.MoveTowards(before, new Vector3(target.x, before.y, target.z), frameDistance);
                // Interpolate only XZ; sample terrain/bridge each frame rather than cutting through sloping ground.
                Vector3 position = transform.position;
                float segmentDistance = Vector2.Distance(new Vector2(before.x, before.z), new Vector2(position.x, position.z));
                traveled += segmentDistance; frameDistance -= segmentDistance;
                float arrivalTolerance = confirmedPlaybackSpeed > 0 ? .00001f : .18f;
                if (Vector2.Distance(new Vector2(target.x, target.z), new Vector2(position.x, position.z)) < arrivalTolerance) path.Dequeue();
                else break;
            }
            // Idle, restored and moving units all use the same surface-relative altitude.
            Vector3 anchored = transform.position;
            anchored.y = SandboxWorld.Surface(anchored.x, anchored.z).y + (IsAirborne ? ReconAltitude : GroundClearance);
            transform.position = anchored;
            if (IsAirborne || destroyed) foreach (Transform rotor in rotors) rotor.Rotate(Vector3.up, dt * (destroyed ? 45 : moving ? 2400 : 1700), Space.Self);
            foreach (Transform wheel in wheels) wheel.Rotate(Vector3.right, traveled * Mathf.Rad2Deg / (0.4f * ModelScale), Space.Self);
            float spawn = Mathf.Clamp01((Time.time - spawnAt) / 0.35f);
            UpdateVisualPose(Time.time, moving, spawn);
            if (route != null && route.gameObject.activeSelf && !confirmedRoute)
            {
                route.positionCount = path.Count + 1; route.SetPosition(0, transform.position + Vector3.up * 0.2f);
                int i = 1; foreach (Vector3 point in path) route.SetPosition(i++, point + Vector3.up * 0.2f);
                if (!IsMoving) route.gameObject.SetActive(false);
            }
        }

        /// <summary>Keep the doubled animated mesh and its pick volume clear of terrain, including banked flight and slopes.</summary>
        private void UpdateVisualPose(float time, bool moving, float spawn)
        {
            visual.localScale = Vector3.one * ModelScale * Mathf.Lerp(.2f, 1, 1 - Mathf.Pow(1 - Mathf.Clamp01(spawn), 3));
            visual.localPosition = IsAirborne ? Vector3.up * Mathf.Sin(time * 2.4f + phase) * .16f
                : Vector3.up * Mathf.Sin(time * 22 + phase) * Mathf.Min(speed, 1) * .025f;
            visual.localRotation = IsAirborne ? Quaternion.Euler(moving ? -5 : Mathf.Sin(time + phase) * 1.3f, 0, Mathf.Sin(time * 1.8f + phase) * 1.4f) : Quaternion.identity;
            visualBounds = renderers[0].bounds;
            for (int i = 1; i < renderers.Length; i++) visualBounds.Encapsulate(renderers[i].bounds);
            // Sample the whole enlarged footprint, not only the model's centre. Lift the visual,
            // not the authoritative XZ/target/root, so restoring or refreshing cannot accumulate offsets.
            float surface = SandboxWorld.HighestSurface(visualBounds);
            float lift = destroyed ? 0 : Mathf.Max(0, surface + (IsAirborne ? ReconAltitude : GroundClearance) - visualBounds.min.y);
            visual.localPosition += Vector3.up * lift;
            visualBounds.center += Vector3.up * lift;
            if (pickCollider == null) return;
            // Convert the animated world bounds to root space; the collider follows scale, bob and lift.
            Matrix4x4 inverse = transform.worldToLocalMatrix;
            Vector3 a = inverse.MultiplyVector(Vector3.right * visualBounds.extents.x);
            Vector3 b = inverse.MultiplyVector(Vector3.up * visualBounds.extents.y);
            Vector3 c = inverse.MultiplyVector(Vector3.forward * visualBounds.extents.z);
            pickCollider.center = inverse.MultiplyPoint3x4(visualBounds.center);
            pickCollider.size = Vector3.Max(new Vector3(Mathf.Abs(a.x) + Mathf.Abs(b.x) + Mathf.Abs(c.x),
                Mathf.Abs(a.y) + Mathf.Abs(b.y) + Mathf.Abs(c.y), Mathf.Abs(a.z) + Mathf.Abs(b.z) + Mathf.Abs(c.z)) * 2,
                new Vector3(3, 1.8f, 3) * ModelScale);
            pickCollider.enabled = !destroyed;
        }
    }
}
