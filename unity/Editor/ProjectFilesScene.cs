// Project Files MCP. Editor only, active scene only. No code evaluation or scene writes.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using MCPForUnity.Editor.Helpers;
using MCPForUnity.Editor.Tools;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;

namespace ProjectFiles.Editor
{
    [McpForUnityTool("project_files_scene", Description = "Indexed active-scene queries and serialized reference lookup for Project Files.")]
    public static class ProjectFilesScene
    {
        public sealed class Parameters
        {
            [ToolParameter("JSON object containing queries and optional refresh/scene filters.")]
            public string request { get; set; }
        }

        static readonly List<GameObject> Objects = new();
        static readonly Dictionary<string, List<GameObject>> ByName = new(StringComparer.Ordinal);
        static readonly Dictionary<int, GameObject> ById = new();
        static bool dirty = true;
        static int handle, generation;
        static int roots;

        static ProjectFilesScene()
        {
            EditorApplication.hierarchyChanged += Invalidate;
            EditorApplication.playModeStateChanged += _ => Invalidate();
            Undo.undoRedoPerformed += Invalidate;
            ObjectChangeEvents.changesPublished += OnChange;
        }

        static void Invalidate() { dirty = true; reverse = null; }

        static void OnChange(ref ObjectChangeEventStream stream)
        {
            if (stream.length > 0) reverse = null;
            for (int i = 0; i < stream.length && !dirty; i++)
            {
                var kind = stream.GetEventType(i);
                if (kind == ObjectChangeKind.ChangeGameObjectOrComponentProperties)
                {
                    stream.GetChangeGameObjectOrComponentPropertiesEvent(i, out var change);
                    // Components and transforms are read live. Only names are indexed.
                    if (ById.ContainsKey(change.instanceId)) Invalidate();
                }
                else if (kind == ObjectChangeKind.CreateGameObjectHierarchy ||
                         kind == ObjectChangeKind.DestroyGameObjectHierarchy ||
                         kind == ObjectChangeKind.ChangeGameObjectParent ||
                         kind == ObjectChangeKind.UpdatePrefabInstances ||
                         kind == ObjectChangeKind.ChangeScene) Invalidate();
            }
        }

        static void Build(Scene scene)
        {
            dirty = true;
            reverse = null;
            Objects.Clear();
            ById.Clear();
            ByName.Clear();
            // GetRootGameObjects omits HideAndDontSave editor previews. Restrict the
            // global inventory to this exact scene, never project assets or other scenes.
            foreach (var t in Resources.FindObjectsOfTypeAll<Transform>())
            {
                if (!t || t.gameObject.scene != scene) continue;
                var go = t.gameObject;
                ById[go.GetInstanceID()] = go;
                Objects.Add(go);
                if (!ByName.TryGetValue(go.name, out var group))
                    ByName[go.name] = group = new List<GameObject>();
                group.Add(go);
            }
            handle = scene.handle;
            roots = scene.rootCount;
            generation++;
            dirty = false;
        }

        static string PathOf(Transform t)
        {
            var names = new Stack<string>();
            for (; t; t = t.parent) names.Push(t.name);
            return string.Join("/", names);
        }

        static float[] XYZ(Vector3 v) => new[] { v.x, v.y, v.z };
        static object Box(Bounds b) => new { center = XYZ(b.center), size = XYZ(b.size) };

        static bool Visible(Renderer r) => r && r.enabled && !r.forceRenderingOff && r.gameObject.activeInHierarchy;

        // Approximate visibility with three sight lines per angle. No colliders or
        // physics simulation needed. Ignore geometry overlapping the subject centre.
        static object Viewpoints(Transform subject, Bounds box, float margin)
        {
            var obstacles = new List<Bounds>();
            var center = box.center;
            float distance = Mathf.Max(1f, margin * box.size.magnitude);
            foreach (var go in Objects)
            {
                if (!go || !go.activeInHierarchy || !go.TryGetComponent<Renderer>(out var r) ||
                    !Visible(r) || r is ParticleSystemRenderer || r is TrailRenderer ||
                    r.transform.IsChildOf(subject)) continue;
                var b = r.bounds;
                if (!b.Contains(center) && b.SqrDistance(center) < distance * distance) obstacles.Add(b);
            }
            var candidates = new List<(Vector3 position, int missed)>();
            for (int i = 0; i < 8; i++)
            {
                var axis = Quaternion.Euler(0, 45 * i, 0) * new Vector3(0, .25f, -1).normalized;
                var pos = center + axis * distance;
                int missed = 0;
                for (int j = -1; j <= 1; j++)
                {
                    Vector3 delta = center + Vector3.up * (j * .7f * box.extents.y) - pos;
                    var ray = new Ray(pos, delta);
                    foreach (var obstacle in obstacles)
                    {
                        if (obstacle.IntersectRay(ray, out var hit) && hit < delta.magnitude - box.extents.magnitude * .35f)
                        { missed++; break; }
                    }
                }
                candidates.Add((pos, missed));
            }
            return candidates.OrderBy(c => c.missed).Select(c =>
                new { position = XYZ(c.position), blocked = c.missed }).ToArray();
        }

        static Dictionary<string, object> Describe(GameObject go, HashSet<string> fields, float margin)
        {
            var t = go.transform;
            var item = new Dictionary<string, object> {
                ["id"] = go.GetInstanceID(), ["name"] = go.name, ["path"] = PathOf(t),
                ["active"] = go.activeSelf, ["activeInHierarchy"] = go.activeInHierarchy
            };
            // Keep the original v1 parent (a Transform ID) exactly as before.
            if (fields.Contains("parent")) item["parent"] = t.parent ? t.parent.GetInstanceID() : 0;
            if (fields.Contains("parent_game_object_id"))
                item["parent_game_object_id"] = t.parent ? t.parent.gameObject.GetInstanceID() : 0;
            if (fields.Contains("position")) item["position"] = XYZ(t.position);
            if (fields.Contains("rotation")) item["rotation"] = XYZ(t.eulerAngles);
            if (fields.Contains("scale")) item["scale"] = XYZ(t.lossyScale);
            if (fields.Contains("children")) item["children"] = t.childCount;
            if (fields.Contains("components")) item["components"] = go.GetComponents<Component>()
                .Select(c => c ? c.GetType().Name : "(missing)").ToArray();
            if (fields.Contains("prefab")) item["prefab"] = PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(go);
            if (fields.Contains("colliders")) item["colliders"] = go.GetComponents<Collider>()
                .Select(c => new { type = c.GetType().Name, enabled = c.enabled, trigger = c.isTrigger,
                    bounds = c.enabled && go.activeInHierarchy ? Box(c.bounds) : null }).ToArray();
            if (fields.Contains("views")) fields.Add("bounds");
            if (fields.Contains("materials") || fields.Contains("renderer") || fields.Contains("bounds"))
            {
                var r = go.GetComponent<Renderer>();
                if (fields.Contains("renderer")) item["renderer"] = r ? new {
                    enabled = r.enabled, hidden = r.forceRenderingOff, bounds = Box(r.bounds) } : null;
                if (fields.Contains("materials")) item["materials"] = r ?
                    r.sharedMaterials.Select(m => m ? m.name : null).ToArray() : Array.Empty<string>();
                if (fields.Contains("bounds"))
                {
                    Bounds? bounds = null;
                    foreach (var child in go.GetComponentsInChildren<Renderer>(true))
                    {
                        if (child is ParticleSystemRenderer || child is TrailRenderer) continue;
                        var b = child.bounds;
                        if (bounds.HasValue) b.Encapsulate(bounds.Value);
                        bounds = b;
                    }
                    item["bounds"] = bounds.HasValue ? Box(bounds.Value) : null;
                    if (bounds.HasValue && fields.Contains("views"))
                        item["views"] = Viewpoints(t, bounds.Value, margin);
                }
            }
            return item;
        }

        static GameObject Owner(UnityEngine.Object obj)
        {
            if (obj is Component comp) return comp.gameObject;
            return obj as GameObject;
        }

        // Build reverse links lazily, only for unrestricted inbound queries.
        // Filtered reads and outbound links inspect just the requested scripts.
        readonly struct Link
        {
            public readonly MonoBehaviour source;
            public readonly int target;
            public readonly string field;
            public Link(MonoBehaviour source, int target, string field)
            { this.source = source; this.target = target; this.field = field; }
        }
        static Dictionary<int, List<Link>> reverse;
        static IEnumerable<Link> ReadLinks(GameObject go, string component)
        {
            foreach (var script in go.GetComponents<MonoBehaviour>())
            {
                if (!script || (component != null && script.GetType().Name != component)) continue;
                using var so = new SerializedObject(script);
                using var prop = so.GetIterator();
                var enter = true;
                while (prop.Next(enter))
                {
                    enter = prop.propertyType == SerializedPropertyType.Generic;
                    if (prop.propertyType != SerializedPropertyType.ObjectReference ||
                        prop.name == "m_GameObject" || prop.name == "m_Script" ||
                        prop.name == "m_CorrespondingSourceObject" || prop.name == "m_PrefabInstance" ||
                        prop.name == "m_PrefabAsset") continue;
                    var dest = Owner(prop.objectReferenceValue);
                    if (dest && ById.ContainsKey(dest.GetInstanceID()))
                        yield return new Link(script, dest.GetInstanceID(), prop.propertyPath);
                }
            }
        }

        static IEnumerable<Link> SelectLinks(HashSet<int> targets, bool outgoing, string component)
        {
            if (outgoing)
                return targets.SelectMany(id => ReadLinks(ById[id], component));
            if (reverse == null && component != null)
                return Objects.Where(go => go).SelectMany(go => ReadLinks(go, component))
                    .Where(link => targets.Contains(link.target));
            if (reverse == null)
            {
                reverse = Objects.Where(go => go).SelectMany(go => ReadLinks(go, null))
                    .GroupBy(link => link.target).ToDictionary(g => g.Key, g => g.ToList());
            }
            return targets.Where(reverse.ContainsKey).SelectMany(id => reverse[id])
                .Where(link => link.source && (component == null || link.source.GetType().Name == component));
        }

        static List<object> Links(HashSet<int> targets, bool outgoing, int limit, string component)
        {
            var links = new List<object>();
            foreach (var link in SelectLinks(targets, outgoing, component).Take(limit))
            {
                var go = link.source.gameObject;
                links.Add(new { from = PathOf(go.transform), sourceId = go.GetInstanceID(),
                    component = link.source.GetType().Name, field = link.field,
                    to = PathOf(ById[link.target].transform), targetId = link.target });
            }
            return links;
        }

        // Additive v1 projection only. Never reflect arbitrary property getters or
        // evaluate code. Fields and missing references have independent coverage.
        static float[] Finite(float[] v) => v.All(n => !float.IsNaN(n) && !float.IsInfinity(n)) ? v : null;

        static object ReadValue(SerializedProperty p, out string kind)
        {
            kind = p == null ? "not_found" : p.propertyType.ToString();
            if (p == null) return null;
            switch (p.propertyType)
            {
                case SerializedPropertyType.Integer: return p.longValue;
                case SerializedPropertyType.Boolean: return p.boolValue;
                case SerializedPropertyType.Float:
                    var n = p.doubleValue;
                    return double.IsInfinity(n) || double.IsNaN(n) ? null : (object)n;
                case SerializedPropertyType.Enum: return p.enumValueIndex;
                case SerializedPropertyType.Vector2: return Finite(new[] { p.vector2Value.x, p.vector2Value.y });
                case SerializedPropertyType.Vector3: return Finite(XYZ(p.vector3Value));
                case SerializedPropertyType.Quaternion:
                    var r = p.quaternionValue;
                    return Finite(new[] { r.x, r.y, r.z, r.w });
                case SerializedPropertyType.Color:
                    var c = p.colorValue;
                    return Finite(new[] { c.r, c.g, c.b, c.a });
                case SerializedPropertyType.ObjectReference:
                    return new { id = p.objectReferenceInstanceIDValue, resolved = p.objectReferenceValue != null };
                default:
                    kind = "unsupported";
                    return null;  // no string values, blobs, managed instances or unbounded arrays
            }
        }

        static object Inspection(GameObject go, JObject q)
        {
            var type = (string)q["inspectComponent"];
            var paths = q["properties"]?.ToObject<string[]>() ?? Array.Empty<string>();
            if (paths.Length > 12 || paths.Any(p => string.IsNullOrWhiteSpace(p) || p.Length > 128))
                throw new ArgumentException("Expected up to twelve short serialized paths.");
            var components = go.GetComponents<Component>();
            var selected = components.Where(c => c && c.GetType().Name == type).Take(2).ToArray();
            var properties = new List<object>();
            if (selected.Length == 1 && paths.Length != 0)
            {
                using var so = new SerializedObject(selected[0]);
                foreach (var path in paths)
                {
                    using var prop = so.FindProperty(path);
                    var value = ReadValue(prop, out string kind);
                    properties.Add(new { path, available = value != null, kind, value });
                }
            }
            bool complete = components.Length <= 24;
            var missing = new List<object>();
            int budget = 512;
            foreach (var component in components.Take(24))
            {
                if (!component) { complete = false; continue; }
                using var so = new SerializedObject(component);
                using var p = so.GetIterator();
                bool descend = true;
                while (p.Next(descend))
                {
                    if (--budget < 0)
                        return new { complete = false, missing, properties };
                    descend = p.propertyType == SerializedPropertyType.Generic && p.depth < 12;
                    if (p.propertyType == SerializedPropertyType.ManagedReference ||
                        (p.propertyType == SerializedPropertyType.Generic && !descend)) complete = false;
                    if (p.propertyType != SerializedPropertyType.ObjectReference ||
                        p.objectReferenceInstanceIDValue == 0 || p.objectReferenceValue) continue;
                    if (missing.Count == 32 || p.propertyPath.Length > 512)
                        return new { complete = false, missing, properties };
                    missing.Add(new { component = component.GetType().Name, path = p.propertyPath,
                        id = p.objectReferenceInstanceIDValue });
                }
            }
            return new { complete, missing, properties };
        }

        static object ObserveAnimator(GameObject go, int layer, string state)
        {
            if (!EditorApplication.isPlaying || EditorApplication.isPaused) return null;
            var candidates = go.GetComponents<Animator>();
            if (candidates.Length != 1) return null;
            var animator = candidates[0];
            if (!animator || !animator.isActiveAndEnabled || !animator.isInitialized ||
                !animator.runtimeAnimatorController || layer >= animator.layerCount ||
                animator.IsInTransition(layer)) return null;
            int hash = animator.GetCurrentAnimatorStateInfo(layer).fullPathHash;
            return hash == 0 ? null : new { layer, state, matches = hash == Animator.StringToHash(state) };
        }

        static object Query(JObject q)
        {
            var fields = new HashSet<string>(q["fields"]?.ToObject<string[]>() ?? new[] { "position" });
            var name = (string)q["name"];
            var id = (int?)q["id"];
            var path = (string)q["path"];
            var parent = (string)q["parent"];
            var prefix = (string)q["prefix"];
            var component = (string)q["component"];
            var active = (bool?)q["active"];
            var origin = q["near"]?.ToObject<float[]>();
            var radius = (float?)q["radius"] ?? -1;
            int limit = Mathf.Clamp((int?)q["limit"] ?? 30, 1, 200);
            if (fields.Contains("inspection") && limit > 12) throw new ArgumentException("Use limit <= 12 for inspection.");
            if (fields.Contains("views") && limit > 2) throw new ArgumentException("Use limit <= 2 for views.");
            float margin = Mathf.Clamp((float?)q["margin"] ?? 1.15f, 1, 5);
            var visible = (bool?)q["visible"];
            int offset = Math.Max(0, (int?)q["offset"] ?? 0);
            int animatorLayer = 0;
            string animatorState = null;
            if (fields.Contains("animator_state"))
            {
                if (string.IsNullOrEmpty(path) || path.Length > 200 || limit > 2 || offset != 0 ||
                    q["animatorLayer"]?.Type != JTokenType.Integer || q["animatorState"]?.Type != JTokenType.String)
                    throw new ArgumentException("Animator state requires a bounded exact object path.");
                animatorLayer = (int)q["animatorLayer"];
                animatorState = (string)q["animatorState"];
                if (animatorLayer < 0 || animatorLayer > 31 || animatorState.Length < 3 ||
                    animatorState.Length > 180 || animatorState.IndexOf('.') < 0 ||
                    animatorState.Any(char.IsControl) || animatorState.Split('.').Any(s => s.Length == 0 || s.Trim() != s))
                    throw new ArgumentException("Invalid Animator layer or full state path.");
            }
            if (origin != null && (origin.Length != 3 || radius < 0))
                throw new ArgumentException("near requires [x,y,z] and radius >= 0");
            IEnumerable<GameObject> source = Objects;
            if (id.HasValue)
                source = ById.TryGetValue(id.Value, out var found) ? new[] { found } : Array.Empty<GameObject>();
            else if (name != null)
                source = ByName.TryGetValue(name, out var matches) ? matches : Enumerable.Empty<GameObject>();
            // High-level clients opt in. The legacy enumeration/order and raw payload
            // are unchanged. Sort before taking a page, never just the returned items.
            var order = (string)q["order"];
            if (order != null)
            {
                if (order != "instance_id") throw new ArgumentException("Unsupported scene ordering.");
                source = source.OrderBy(go => go ? go.GetInstanceID() : 0);
            }
            var output = new List<object>();
            var ids = new HashSet<int>();
            int count = 0;
            foreach (var go in source)
            {
                if (!go || (active.HasValue && go.activeInHierarchy != active.Value)) continue;
                if (name != null && go.name != name) continue;
                if (visible.HasValue && Visible(go.GetComponent<Renderer>()) != visible.Value) continue;
                if (prefix != null && !go.name.StartsWith(prefix, StringComparison.Ordinal)) continue;
                if (path != null && PathOf(go.transform) != path) continue;
                if (parent != null && PathOf(go.transform.parent) != parent) continue;
                if (component != null && !go.GetComponent(component)) continue;
                if (origin != null && (go.transform.position - new Vector3(origin[0], origin[1], origin[2])).sqrMagnitude > radius * radius) continue;
                if (count++ < offset || output.Count >= limit) continue;
                ids.Add(go.GetInstanceID());
                var item = Describe(go, fields, margin);
                if (fields.Contains("inspection")) item["inspection"] = Inspection(go, q);
                if (animatorState != null) item["animator_state"] = ObserveAnimator(go, animatorLayer, animatorState);
                output.Add(item);
            }
            var result = new Dictionary<string, object> {
                ["key"] = (string)q["key"], ["matched"] = count,
                ["truncated"] = count > offset + output.Count, ["objects"] = output
            };
            if (order != null) result["order"] = order;
            if (q["links"] != null)
            {
                string direction = (string)q["links"];
                if (direction != "in" && direction != "out") throw new ArgumentException("links must be in or out");
                var links = ids.Count == 0 ? new List<object>() :
                    Links(ids, direction == "out", limit + 1, (string)q["source_component"]);
                result["linksTruncated"] = links.Count > limit;
                result["links"] = links.Take(limit).ToArray();
            }
            return result;
        }

        public static object HandleCommand(JObject parameters)
        {
            try
            {
                var watch = Stopwatch.StartNew();
                string json = (string)parameters["request"];
                if (string.IsNullOrEmpty(json) || json.Length > 32000) return new ErrorResponse("Expected a bounded request.");
                var request = JObject.Parse(json);
                var scene = SceneManager.GetActiveScene();
                if (!scene.IsValid() || !scene.isLoaded || EditorApplication.isCompiling)
                    return new ErrorResponse("Active scene not ready.");
                if (request["assets"] != null && !string.Equals((string)request["assets"], Application.dataPath,
                    Application.platform == RuntimePlatform.WindowsEditor ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal))
                    return new ErrorResponse("Unity project does not match the selected workspace.");
                if (request["scene"] != null && (string)request["scene"] != scene.path)
                    return new ErrorResponse("Active scene changed.");
                if (request["playLease"] != null && !ProjectFilesPlaytest.Owns((string)request["playLease"]))
                    return new ErrorResponse("Playtest no longer owns this session.");
                var queries = request["queries"] as JArray;
                if (queries == null || queries.Count > 12 || queries.Any(q => q.Type != JTokenType.Object))
                    return new ErrorResponse("Expected up to 12 queries.");
                bool rebuild = dirty || handle != scene.handle || roots != scene.rootCount ||
                    (bool?)request["refresh"] == true || EditorApplication.isPlaying;
                if (rebuild) Build(scene);
                double indexMs = watch.Elapsed.TotalMilliseconds;
                bool linksCached = reverse != null;
                var results = queries.Cast<JObject>().Select(Query).ToArray();
                return new SuccessResponse("Project Files scene", new {
                    version = 1, scene = scene.path, playing = Application.isPlaying,
                    generation, linksCached, rebuilt = rebuild, indexed = Objects.Count, indexMs,
                    elapsedMs = watch.Elapsed.TotalMilliseconds, results
                });
            }
            catch (Exception error) { return new ErrorResponse(error.Message); }
        }
    }

    // A lease exists only in this Editor process. SessionState survives the two
    // assembly reloads. No scene save, EditorPrefs changes or synthetic input.
    [InitializeOnLoad]
    [McpForUnityTool("project_files_playtest", Description = "Single-use Play Mode lifecycle for Project Files scene checks.")]
    public static class ProjectFilesPlaytest
    {
        public sealed class Parameters
        {
            [ToolParameter("JSON containing action, assets, scene and a one-use lease.")]
            public string request { get; set; }
        }

        const string Key = "ProjectFiles.Playtest.v1";
        static readonly string EditorId = SessionState.GetString(Key + ".editor", Guid.NewGuid().ToString("N"));
        static string ticket, ticketScene;
        static double ticketUntil;
        static int ticketHandle;
        static JObject active;

        static ProjectFilesPlaytest()
        {
            SessionState.SetString(Key + ".editor", EditorId);
            string saved = SessionState.GetString(Key, "");
            if (saved.Length > 0) active = JObject.Parse(saved);
            EditorApplication.playModeStateChanged += Transition;
            Subscribe();
        }

        static string Phase => (string)active?["phase"];
        static double Now => EditorApplication.timeSinceStartup;
        static bool Expired => Now >= (double)active["until"];

        static void Set(string phase)
        {
            active["phase"] = phase;
            SessionState.SetString(Key, active.ToString(Newtonsoft.Json.Formatting.None));
            EditorApplication.update -= Watch;
            Subscribe();
        }

        static void Subscribe()
        {
            if (Phase == "playing" || Phase == "queued" || Phase == "finishing")
                EditorApplication.update += Watch;
        }

        static void Transition(PlayModeStateChange change)
        {
            ticket = null;
            if (active == null) return;
            switch (change)
            {
                case PlayModeStateChange.ExitingEditMode:
                    Set(Phase == "starting" ? "entering" : "lost");
                    break;
                case PlayModeStateChange.EnteredPlayMode:
                    Set(Phase == "entering" ? "playing" : "lost");
                    break;
                case PlayModeStateChange.ExitingPlayMode:
                    Set(Phase == "stopping" ? "exiting" : "lost");
                    break;
                case PlayModeStateChange.EnteredEditMode:
                    Set(Phase == "exiting" ? "ended" : "lost");
                    break;
            }
        }

        // delayCall waits for GUI updates and can starve while Unity is in
        // the background. An editor update also runs without Inspector repaints.
        static void Watch()
        {
            if (Phase == "queued")
            {
                Begin((string)active["lease"]);
                return;
            }
            if ((Phase == "finishing" || (Phase == "playing" && Expired)) && EditorApplication.isPlaying &&
                EditorApplication.isPlayingOrWillChangePlaymode)
                Stop();
        }

        static void Stop()
        {
            Set("stopping");
            EditorApplication.ExitPlaymode();
        }

        static bool Ready(Scene scene) =>
            !EditorApplication.isPlayingOrWillChangePlaymode && !EditorApplication.isPlaying &&
            !EditorApplication.isPaused && !EditorApplication.isCompiling && !EditorApplication.isUpdating &&
            !EditorUtility.scriptCompilationFailed && SceneManager.sceneCount == 1 &&
            scene.IsValid() && scene.isLoaded && !string.IsNullOrEmpty(scene.path) &&
            !UnityEditor.SceneManagement.EditorSceneManager.playModeStartScene &&
            UnityEditor.SceneManagement.PrefabStageUtility.GetCurrentPrefabStage() == null &&
            !(EditorSettings.enterPlayModeOptionsEnabled &&
              (EditorSettings.enterPlayModeOptions & EnterPlayModeOptions.DisableSceneReload) != 0);

        static string Signature(Scene scene)
        {
            var names = new System.Text.StringBuilder();
            foreach (var go in scene.GetRootGameObjects())
                names.Append(go.name.Length).Append(':').Append(go.name).Append('/').Append(go.transform.childCount).Append(';');
            return Hash128.Compute(names.ToString()).ToString();
        }

        static bool Matches(Scene scene) => Ready(scene) && scene.path == (string)active["scene"] &&
            scene.isDirty == (bool)active["dirty"] && scene.rootCount == (int)active["roots"] &&
            Signature(scene) == (string)active["signature"];

        static void Begin(string lease)
        {
            if (Phase != "queued" || (string)active["lease"] != lease) return;
            if (Expired || !Matches(SceneManager.GetActiveScene())) { Set("lost"); return; }
            Set("starting");
            EditorApplication.EnterPlaymode();
        }

        public static bool Owns(string lease) => Phase == "playing" && !Expired &&
            (string)active["lease"] == lease && EditorApplication.isPlaying &&
            EditorApplication.isPlayingOrWillChangePlaymode && !EditorApplication.isPaused;

        public static object HandleCommand(JObject parameters)
        {
            try
            {
                string raw = (string)parameters["request"];
                if (string.IsNullOrEmpty(raw) || raw.Length > 4096) return new ErrorResponse("Invalid playtest.");
                var q = JObject.Parse(raw);
                var scene = SceneManager.GetActiveScene();
                string action = (string)q["action"], lease = (string)q["lease"];
                bool same = scene.path == (string)q["scene"] && string.Equals(Application.dataPath,
                    (string)q["assets"], Application.platform == RuntimePlatform.WindowsEditor ?
                    StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal);
                if (!same || !Guid.TryParseExact(lease, "N", out _)) return new ErrorResponse("Wrong playtest scope.");
                object Reply(string phase) => new SuccessResponse("Project Files playtest", new {
                    version = 1, phase, lease, editor = EditorId, assets = Application.dataPath,
                    scene = scene.path, dirty = scene.isDirty, roots = scene.rootCount,
                    restored = phase == "ended" && Matches(scene)
                });
                if (action == "prepare")
                {
                    if (!Ready(scene) || (active != null && Phase != "ended" && Phase != "lost" && !Expired))
                        return Reply("blocked");
                    ticket = lease;
                    ticketScene = scene.path;
                    ticketHandle = scene.handle;
                    ticketUntil = Now + 5;
                    return Reply("prepared");
                }
                if ((string)q["editor"] != EditorId) return Reply("lost");
                if (action == "start")
                {
                    int ms = (int)q["durationMs"];
                    if (ticket != lease || Now >= ticketUntil || !Ready(scene) || ticketScene != scene.path ||
                        ticketHandle != scene.handle || ms < 500 || ms > 90000) return Reply("blocked");
                    ticket = null;
                    active = new JObject { ["lease"] = lease, ["scene"] = scene.path,
                        ["dirty"] = scene.isDirty, ["roots"] = scene.rootCount,
                        ["signature"] = Signature(scene), ["until"] = Now + ms / 1000.0 };
                    Set("queued");
                    return Reply("queued");
                }
                if (active == null || lease != (string)active["lease"] || scene.path != (string)active["scene"])
                    return Reply("lost");
                if (action == "status")
                {
                    if (Phase == "playing" && (!Owns(lease) || EditorApplication.isCompiling ||
                        EditorApplication.isUpdating || !scene.isLoaded)) return Reply("busy");
                    if (Phase == "ended" && !Ready(scene)) return Reply("busy");
                    return Reply(Phase);
                }
                if (action == "finish" && Owns(lease))
                {
                    Set("finishing");
                    return Reply("finishing");
                }
                return Reply("lost");
            }
            catch (Exception) { return new ErrorResponse("Invalid playtest request."); }
        }
    }
}
