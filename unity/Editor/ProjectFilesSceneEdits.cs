// Confirmed, single-use Edit Mode changes with Unity Undo. No scene save.
using System;
using System.Collections.Generic;
using System.Linq;
using MCPForUnity.Editor.Helpers;
using MCPForUnity.Editor.Tools;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;

namespace ProjectFiles.Editor
{
    [McpForUnityTool("project_files_scene_edits", Description = "Preview and confirm a bounded scene edit with Undo.")]
    public static class ProjectFilesSceneEdits
    {
        public sealed class Parameters
        {
            [ToolParameter("A JSON object: action, assets, scene and ordered operations.")]
            public string request { get; set; }
        }

        const string Label = "Project Files scene edit";
        sealed class Preview
        {
            public int Handle;
            public string Ticket;
            public double Expires;
            public JArray Operations;
            public Dictionary<int, GameObject> Originals;
        }

        static Preview pending;

        static ProjectFilesSceneEdits()
        {
            EditorApplication.hierarchyChanged += Clear;
            EditorApplication.playModeStateChanged += _ => Clear();
            Undo.undoRedoPerformed += Clear;
            ObjectChangeEvents.changesPublished += OnChange;
        }

        static void Clear() => pending = null;
        static void OnChange(ref ObjectChangeEventStream changes)
        {
            if (changes.length != 0) Clear();
        }

        static void Need(bool ok)
        {
            if (!ok) throw new ArgumentException("Refused scene edit.");
        }

        static void Only(JObject item, params string[] fields)
        {
            Need(item != null && item.Properties().All(p => fields.Contains(p.Name, StringComparer.Ordinal)));
        }

        static string Text(JToken value, int max = 100)
        {
            Need(value != null && value.Type == JTokenType.String);
            string s = (string)value;
            Need(!string.IsNullOrWhiteSpace(s) && s.Trim() == s && s.Length <= max && !s.Any(char.IsControl));
            return s;
        }

        static float Number(JToken value, double minimum = -100000)
        {
            Need(value != null && (value.Type == JTokenType.Integer || value.Type == JTokenType.Float));
            double n = (double)value;
            Need(n >= minimum && n <= 100000);
            return (float)n;
        }

        static Vector3 Vector(JToken value, double minimum = -100000)
        {
            Need(value is JArray v && v.Count == 3);
            return new Vector3(Number(value[0], minimum), Number(value[1], minimum), Number(value[2], minimum));
        }

        static void Context(Scene scene, JObject request)
        {
            Need(scene.IsValid() && scene.isLoaded && SceneManager.sceneCount == 1 &&
                 !EditorApplication.isPlayingOrWillChangePlaymode && !Application.isPlaying &&
                 !EditorApplication.isCompiling && !EditorApplication.isUpdating &&
                 PrefabStageUtility.GetCurrentPrefabStage() == null && !EditorSceneManager.IsPreviewScene(scene));
            Need(string.Equals(Text(request["assets"], 2048), Application.dataPath,
                Application.platform == RuntimePlatform.WindowsEditor ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal));
            Need(scene.path.StartsWith("Assets/", StringComparison.Ordinal) &&
                 scene.path.EndsWith(".unity", StringComparison.Ordinal) && scene.path == Text(request["scene"], 512));
        }

        static void CheckObject(GameObject go, Scene scene)
        {
            Need(go && go.scene == scene && !EditorUtility.IsPersistent(go) &&
                 !PrefabUtility.IsPartOfAnyPrefab(go) && go.hideFlags == HideFlags.None);
            int count = 0;
            var stack = new Stack<Transform>();
            stack.Push(go.transform);
            while (stack.Count > 0)
            {
                var t = stack.Pop();
                Need(++count <= 64 && t.childCount <= 64 && !PrefabUtility.IsPartOfAnyPrefab(t.gameObject));
                foreach (var component in t.GetComponents<Component>())
                    Need(component && (component.GetType() == typeof(Transform) || component is BoxCollider ||
                        component is SphereCollider || component is MeshFilter || component is MeshRenderer));
                for (int i = 0; i < t.childCount; i++) stack.Push(t.GetChild(i));
            }
        }

        static Dictionary<int, GameObject> Validate(JArray operations, Scene scene)
        {
            Need(operations != null && operations.Count >= 1 && operations.Count <= 24);
            var keys = new HashSet<string>(StringComparer.Ordinal);
            var objects = new Dictionary<int, GameObject>();
            void Target(JToken value)
            {
                Need(value != null);
                if (value.Type == JTokenType.String)
                {
                    Need(keys.Contains(Text(value, 40)));
                    return;
                }
                Need(value.Type == JTokenType.Integer && (int)value != 0);
                int id = (int)value;
                if (objects.ContainsKey(id)) return;
                var go = EditorUtility.InstanceIDToObject(id) as GameObject;
                CheckObject(go, scene);
                objects.Add(id, go);
            }

            foreach (var token in operations)
            {
                Need(token is JObject);
                var item = (JObject)token;
                string op = Text(item["op"]);
                switch (op)
                {
                    case "create":
                    case "duplicate":
                        Only(item, "op", "name", "key", "target", "parent");
                        if (op == "duplicate") Target(item["target"]); else Need(item["target"] == null);
                        if (item["parent"] != null) Target(item["parent"]);
                        string name = Text(item["name"]);
                        Need(!name.Contains("/") && !name.Contains("\\") && name != "." && name != "..");
                        string key = Text(item["key"], 40);
                        Need((char.IsLetter(key[0]) || key[0] == '_') &&
                             key.All(c => c < 128 && (char.IsLetterOrDigit(c) || c == '_')) && keys.Add(key));
                        break;
                    case "transform":
                        Only(item, "op", "target", "position", "rotation", "local_scale");
                        Target(item["target"]);
                        Need(item.Count > 2);
                        if (item["position"] != null) Vector(item["position"]);
                        if (item["rotation"] != null) Vector(item["rotation"]);
                        if (item["local_scale"] != null) Vector(item["local_scale"], .0001);
                        break;
                    case "add_component":
                    case "configure":
                        Only(item, "op", "target", "component", "properties");
                        Target(item["target"]);
                        string type = Text(item["component"]);
                        Need(type == "BoxCollider" || type == "SphereCollider");
                        var values = item["properties"] as JObject;
                        Need(values != null && (op == "add_component" || values.Count > 0));
                        foreach (var p in values.Properties())
                        {
                            if (p.Name == "enabled" || p.Name == "isTrigger") Need(p.Value.Type == JTokenType.Boolean);
                            else if (p.Name == "center") Vector(p.Value);
                            else if (p.Name == "size" && type == "BoxCollider") Vector(p.Value, .0001);
                            else if (p.Name == "radius" && type == "SphereCollider") Number(p.Value, .0001);
                            else Need(false);
                        }
                        break;
                    case "align":
                    case "distribute":
                        Only(item, "op", "targets", "axis");
                        var ids = item["targets"] as JArray;
                        Need(ids != null && ids.Count >= (op == "align" ? 2 : 3) && ids.Count <= 12 &&
                             ids.Select(i => i.ToString(Formatting.None)).Distinct().Count() == ids.Count);
                        Need(new[] { "x", "y", "z" }.Contains(Text(item["axis"])));
                        foreach (var id in ids) Target(id);
                        break;
                    case "place":
                        Only(item, "op", "target", "surface", "clearance");
                        Target(item["target"]); Target(item["surface"]);
                        Need(!JToken.DeepEquals(item["target"], item["surface"]));
                        Number(item["clearance"], 0);
                        break;
                    default: Need(false); break;
                }
            }
            return objects;
        }

        public static object HandleCommand(JObject parameters)
        {
            try
            {
                var json = (string)parameters["request"];
                Need(!string.IsNullOrEmpty(json) && json.Length <= 32000);
                var request = JObject.Parse(json, new JsonLoadSettings {
                    DuplicatePropertyNameHandling = DuplicatePropertyNameHandling.Error
                });
                Only(request, "assets", "scene", "action", "operations", "ticket", "confirm");
                var scene = SceneManager.GetActiveScene();
                Context(scene, request);
                var action = Text(request["action"]);
                var ops = request["operations"] as JArray;
                if (action == "plan")
                {
                    Need(request["ticket"] == null);
                    var originals = Validate(ops, scene);
                    pending = new Preview {
                        Ticket = Guid.NewGuid().ToString("N"), Handle = scene.handle,
                        Expires = EditorApplication.timeSinceStartup + 30, Operations = ops, Originals = originals
                    };
                    return new SuccessResponse("Preview only; no changes", new {
                        version = 1, scene = scene.path, playing = false, observed = true,
                        applied = false, supportsUndoApply = true, count = ops.Count, ticket = pending.Ticket
                    });
                }
                Need(action == "apply");
                Need(request["confirm"]?.Type == JTokenType.Boolean && (bool)request["confirm"]);
                var plan = pending;
                Clear();  // single attempt, even if a post-validation error occurs
                Need(plan != null && plan.Handle == scene.handle && plan.Ticket == Text(request["ticket"], 32) &&
                     EditorApplication.timeSinceStartup <= plan.Expires && JToken.DeepEquals(ops, plan.Operations));
                var current = Validate(ops, scene);
                Need(plan.Originals.All(pair => pair.Value && current.TryGetValue(pair.Key, out var go) && pair.Value == go));
                Context(SceneManager.GetActiveScene(), request);
                Apply(ops, current);
                return new SuccessResponse("Scene edited, not saved", new {
                    version = 1, scene = scene.path, playing = false, observed = true, applied = true,
                    ticket = plan.Ticket, count = ops.Count, undo = Label, saved = false
                });

            }
            catch (Exception) { return new ErrorResponse("Scene operation not confirmed. Inspect editor state before retrying."); }
        }


        static void ColliderEdit(GameObject go, JObject item)
        {
            var type = (string)item["component"] == "BoxCollider" ? typeof(BoxCollider) : typeof(SphereCollider);
            var found = go.GetComponents(type);
            bool add = (string)item["op"] == "add_component";
            Need(found.Length == (add ? 0 : 1));
            var c = (Collider)(add ? Undo.AddComponent(go, type) : found[0]);
            Need(c != null);
            Undo.RecordObject(c, Label);
            foreach (var p in ((JObject)item["properties"]).Properties())
            {
                if (p.Name == "enabled") c.enabled = (bool)p.Value;
                else if (p.Name == "isTrigger") c.isTrigger = (bool)p.Value;
                else if (p.Name == "radius") ((SphereCollider)c).radius = Number(p.Value, .0001);
                else if (p.Name == "size") ((BoxCollider)c).size = Vector(p.Value, .0001);
                else if (p.Name == "center")
                {
                    if (c is BoxCollider box) box.center = Vector(p.Value);
                    else ((SphereCollider)c).center = Vector(p.Value);
                }
            }
        }

        // Analytic support only for horizontal boxes. No physics step or global raycast.
        // Compute all transformed extents after earlier edits in the *same* batch.
        static void Place(GameObject go, GameObject surface, float clearance)
        {
            Need(go != surface && !go.transform.IsChildOf(surface.transform) && !surface.transform.IsChildOf(go.transform));
            var box = go.GetComponents<BoxCollider>().Single();
            var floor = surface.GetComponents<BoxCollider>().Single();
            Need(box.enabled && floor.enabled && !floor.isTrigger && floor.gameObject.activeInHierarchy);
            var t = go.transform;
            var s = surface.transform;
            Vector3 dx = s.TransformVector(Vector3.right), dz = s.TransformVector(Vector3.forward);
            Need(Mathf.Abs(dx.y) < .00001f && Mathf.Abs(dz.y) < .00001f && s.TransformVector(Vector3.up).y > .00001f);
            var center = t.TransformPoint(box.center);
            var top = s.TransformPoint(floor.center + Vector3.up * (floor.size.y / 2));
            var point = s.InverseTransformPoint(new Vector3(center.x, top.y, center.z)) - floor.center;
            Need(Mathf.Abs(point.x) <= floor.size.x / 2 && Mathf.Abs(point.z) <= floor.size.z / 2);
            var size = box.size * .5f;
            float half = Mathf.Abs(t.TransformVector(Vector3.right * size.x).y) +
                         Mathf.Abs(t.TransformVector(Vector3.up * size.y).y) +
                         Mathf.Abs(t.TransformVector(Vector3.forward * size.z).y);
            Undo.RecordObject(t, Label);
            t.position += Vector3.up * (top.y + clearance + half - center.y);
        }

        static void Apply(JArray ops, Dictionary<int, GameObject> originals)
        {
            var created = new Dictionary<string, GameObject>(StringComparer.Ordinal);
            GameObject Resolve(JToken value) => value.Type == JTokenType.String ? created[(string)value] : originals[(int)value];
            Undo.IncrementCurrentGroup();
            int group = Undo.GetCurrentGroup();
            Undo.SetCurrentGroupName(Label);
            try
            {
                foreach (var item in ops.Cast<JObject>())
                {
                    string op = (string)item["op"];
                    if (op == "create" || op == "duplicate")
                    {
                        var parent = item["parent"] == null ? null : Resolve(item["parent"]).transform;
                        var original = op == "duplicate" ? Resolve(item["target"]) : null;
                        if (original) Need(original.transform.childCount == 0 && original.transform != parent);
                        var go = original ? UnityEngine.Object.Instantiate(original) : new GameObject();
                        Undo.RegisterCreatedObjectUndo(go, Label);
                        go.name = (string)item["name"];
                        if (parent) Undo.SetTransformParent(go.transform, parent, Label);
                        created.Add((string)item["key"], go);
                    }
                    else if (op == "align" || op == "distribute")
                    {
                        int axis = "xyz".IndexOf((string)item["axis"], StringComparison.Ordinal);
                        var targets = item["targets"].Select(id => Resolve(id).transform).ToArray();
                        Need(targets.All(a => targets.All(b => a == b || !a.IsChildOf(b))));
                        float first = targets[0].position[axis];
                        float last = targets[targets.Length - 1].position[axis];
                        for (int i = 1; i < targets.Length; i++)
                        {
                            if (op == "distribute" && i == targets.Length - 1) break;
                            var pos = targets[i].position;
                            pos[axis] = op == "align" ? first : Mathf.Lerp(first, last, (float)i / (targets.Length - 1));
                            Undo.RecordObject(targets[i], Label);
                            targets[i].position = pos;
                        }
                    }
                    else
                    {
                        var go = Resolve(item["target"]);
                        if (op == "transform")
                        {
                            var t = go.transform;
                            Undo.RecordObject(t, Label);
                            if (item["position"] != null) t.position = Vector(item["position"]);
                            if (item["rotation"] != null) t.eulerAngles = Vector(item["rotation"]);
                            if (item["local_scale"] != null) t.localScale = Vector(item["local_scale"], .0001);
                        }
                        else if (op == "place") Place(go, Resolve(item["surface"]), Number(item["clearance"], 0));
                        else ColliderEdit(go, item);
                    }
                }
                Undo.FlushUndoRecordObjects();
                Undo.CollapseUndoOperations(group);
            }
            catch
            {
                Undo.FlushUndoRecordObjects();
                Undo.RevertAllDownToGroup(group);
                throw;
            }
            finally { Undo.IncrementCurrentGroup(); }
        }

    }
}
