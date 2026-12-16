// Inspect assets and create a new prefab only after confirmed preflight.
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text.RegularExpressions;
using MCPForUnity.Editor.Helpers;
using MCPForUnity.Editor.Tools;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;

namespace ProjectFiles.Editor
{
    [McpForUnityTool("project_files_asset", Description = "Inspect assets and create new staged prefabs using a single-use ticket.")]
    public static class ProjectFilesAsset
    {
        public sealed class Parameters
        {
            [ToolParameter("One version-bound Project Files asset request.")]
            public string request { get; set; }
        }

        static bool Enabled => !EditorApplication.isPlayingOrWillChangePlaymode &&
            !EditorApplication.isUpdating && !EditorApplication.isCompiling;

        static void Require(bool ok)
        {
            if (!ok) throw new InvalidOperationException();
        }

        static string Field(JObject o, string name)
        {
            Require(o[name]?.Type == JTokenType.String);
            return (string)o[name];
        }

        static string Physical(string path)
        {
            Require(path != null && path.Length <= 240 && path.StartsWith("Assets/", StringComparison.Ordinal));
            Require(!path.Any(c => char.IsControl(c) || "\\<>:\"|?*~".Contains(c)));
            foreach (var part in path.Split('/'))
                Require(part.Length > 0 && !part.StartsWith(".") && !part.EndsWith(" ") && !part.EndsWith(".") &&
                    !Regex.IsMatch(part, @"\A(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]) *(?:\.|\z)",
                        RegexOptions.CultureInvariant | RegexOptions.IgnoreCase));
            string root = Path.GetDirectoryName(Application.dataPath);
            Require(Path.GetFullPath(Directory.GetCurrentDirectory()) == Path.GetFullPath(root));
            string file = Path.Combine(root, path);
            var dir = new DirectoryInfo(Path.GetDirectoryName(file));
            for (; dir != null; dir = dir.Parent)
                Require(dir.Exists && (dir.Attributes & FileAttributes.ReparsePoint) == 0);
            return file;
        }

        static string Hash(string path, string expectedGuid = null)
        {
            var file = new FileInfo(Physical(path));
            Require(file.Exists && (file.Attributes & FileAttributes.ReparsePoint) == 0);
            using var stream = file.Open(FileMode.Open, FileAccess.Read, FileShare.Read);
            Require(stream.Length > 0 && stream.Length <= 8 * 1024 * 1024);
            if (expectedGuid != null)
            {
                var header = new byte[4096];
                int count = stream.Read(header, 0, header.Length);
                var text = System.Text.Encoding.UTF8.GetString(header, 0, count).TrimStart('\ufeff');
                var ids = Regex.Matches(text, @"^guid:[ \t]*([0-9a-f]{32})[ \t]*\r?$", RegexOptions.Multiline);
                Require(ids.Count == 1 && ids[0].Groups[1].Value == expectedGuid);
                stream.Position = 0;
            }
            using var sha = SHA256.Create();
            return BitConverter.ToString(sha.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
        }

        static string Validate(JObject q, string path)
        {
            Require(!EditorApplication.isCompiling && !EditorApplication.isUpdating &&
                    !EditorApplication.isPlayingOrWillChangePlaymode && Field(q, "assets") == Application.dataPath);
            Require(Regex.IsMatch(path, @"\.(fbx|obj|glb|gltf|blend|dae|mat|prefab|png|jpg|jpeg|tga|psd|exr|tif|tiff)\z",
                                  RegexOptions.IgnoreCase | RegexOptions.CultureInvariant));
            Require(Hash(path) == Field(q, "sha256"));
            var guid = AssetDatabase.AssetPathToGUID(path);
            Require(Hash(path + ".meta", guid) == Field(q, "meta_sha256"));
            Require(!string.IsNullOrEmpty(guid) && AssetDatabase.GUIDToAssetPath(guid) == path);
            return guid;
        }

        static JObject Receipt(JObject q, string guid, string effect)
        {
            return new JObject {
                ["version"] = 1, ["operation"] = Field(q, "operation"), ["effect"] = effect,
                ["assets"] = Application.dataPath, ["path"] = Field(q, "path"), ["guid"] = guid,
                ["sha256"] = Field(q, "sha256"), ["meta_sha256"] = Field(q, "meta_sha256")
            };
        }

        static object Inventory(JObject q, string path, string guid)
        {
            Require(q["limit"]?.Type == JTokenType.Integer);
            int limit = (int)q["limit"];
            Require(limit > 0 && limit <= 100);
            var main = AssetDatabase.LoadMainAssetAtPath(path);
            Require(main != null);
            var assets = AssetDatabase.LoadAllAssetsAtPath(path);
            var rows = new JArray();
            int skipped = 0;
            foreach (var obj in assets.Take(limit))
            {
                if (!obj || !AssetDatabase.TryGetGUIDAndLocalFileIdentifier(obj, out string g, out long id)
                    || g != guid || id == 0)
                {
                    skipped++;
                    continue;
                }
                rows.Add(new JObject {
                    ["file_id"] = id.ToString(CultureInfo.InvariantCulture),
                    ["type"] = obj.GetType().Name, ["main"] = obj == main
                });
            }
            var go = main as GameObject;
            var kind = go ? PrefabUtility.GetPrefabAssetType(go) : PrefabAssetType.NotAPrefab;
            int mods = -1;
            if (kind == PrefabAssetType.Variant)
            {
                var changes = PrefabUtility.GetPropertyModifications(go);
                if (changes != null) mods = changes.Length;
            }
            Require(Validate(q, path) == guid);
            var data = Receipt(q, guid, "none");
            data["kind"] = kind.ToString();
            data["rows"] = rows;
            data["total"] = assets.Length;
            data["skipped"] = skipped;
            string ticket = "";
            if (Field(q, "operation") == "preflight" && Enabled)
                ticket = Preflight(q, path, guid);
            data["editor_scene"] = SceneManager.GetActiveScene().path;
            data["enabled"] = !string.IsNullOrEmpty(ticket);
            data["ticket"] = ticket;
            data["override_count"] = mods;
            return new SuccessResponse("Asset inventory", data);
        }

        const string Stage = "Assets/ProjectFilesStaging/";
        // Capabilities live only in this editor domain for at most one minute.
        static readonly Dictionary<string, (double end, string key)> Pending = new(StringComparer.Ordinal);

        static string Key(JObject q, string guid)
        {
            return string.Join("|", Application.dataPath, Field(q, "path"), Field(q, "sha256"),
                Field(q, "meta_sha256"), guid, Field(q, "target"), Flag(q, "variant").ToString(),
                Flag(q, "box_collider").ToString(), Flag(q, "lod_group").ToString(),
                SceneManager.GetActiveScene().path, SceneManager.GetActiveScene().handle.ToString(CultureInfo.InvariantCulture));
        }

        static string Preflight(JObject q, string path, string guid)
        {
            ValidateStage(q, path);
            var now = EditorApplication.timeSinceStartup;
            foreach (string item in Pending.Where(k => k.Value.end <= now).Select(k => k.Key).ToList())
                Pending.Remove(item);
            Require(Pending.Count < 16);
            var ticket = Guid.NewGuid().ToString("N");
            Pending.Add(ticket, (now + 60, Key(q, guid)));
            return ticket;
        }

        static bool Flag(JObject q, string name)
        {
            Require(q[name]?.Type == JTokenType.Boolean);
            return (bool)q[name];
        }

        static void EmptyPath(string path)
        {
            var full = Physical(path);
            try { File.GetAttributes(full); }
            catch (FileNotFoundException) { return; }
            throw new IOException();
        }

        static void Fresh(string path)
        {
            EmptyPath(path);
            EmptyPath(path + ".meta");
            Require(string.IsNullOrEmpty(AssetDatabase.AssetPathToGUID(path)));
        }

        static bool Allowed(GameObject source)
        {
            var parts = source.GetComponentsInChildren<Component>(true);
            return parts.Length > 0 && parts.Length <= 256 && parts.All(c =>
                c is Transform || c is MeshRenderer || c is MeshFilter || c is BoxCollider ||
                c is SphereCollider || c is CapsuleCollider || c is MeshCollider || c is LODGroup);
        }

        static void Configure(GameObject go, bool box, bool lod)
        {
            if (box)
            {
                Require(go.GetComponentsInChildren<Collider>(true).Length == 0);
                var mesh = go.GetComponent<MeshFilter>();
                Require(mesh && mesh.sharedMesh);
                var b = mesh.sharedMesh.bounds;
                Require(b.size.x > 0 && b.size.y > 0 && b.size.z > 0 && b.size.sqrMagnitude < 1e10f
                        && b.center.sqrMagnitude < 1e10f);
                var collider = go.AddComponent<BoxCollider>();
                collider.center = b.center;
                collider.size = b.size;
            }
            if (lod)
            {
                Require(go.GetComponentsInChildren<LODGroup>(true).Length == 0);
                var renderers = go.GetComponentsInChildren<MeshRenderer>(true);
                Require(renderers.Length == 2);
                var high = renderers.Single(r => r.name.EndsWith("_LOD0", StringComparison.Ordinal));
                var low = renderers.Single(r => r.name.EndsWith("_LOD1", StringComparison.Ordinal));
                Require(high.name.Substring(0, high.name.Length - 5) == low.name.Substring(0, low.name.Length - 5));
                var group = go.AddComponent<LODGroup>();
                group.SetLODs(new[] { new LOD(.5f, new Renderer[] { high }), new LOD(.05f, new Renderer[] { low }) });
                group.RecalculateBounds();
            }
        }

        static void Verify(GameObject result, GameObject source, bool variant, bool box, bool lod)
        {
            Require(result && Allowed(result));
            Require(PrefabUtility.GetPrefabAssetType(result) ==
                    (variant ? PrefabAssetType.Variant : PrefabAssetType.Regular));
            if (variant) Require(PrefabUtility.GetCorrespondingObjectFromSource(result) == source);
            if (box) Require(result.GetComponent<BoxCollider>() != null);
            if (lod) { var group = result.GetComponent<LODGroup>(); Require(group && group.lodCount == 2); }
        }

        static void ValidateStage(JObject q, string path)
        {
            var target = Field(q, "target");
            Require(Enabled);
            Require(Regex.IsMatch(path, @"\AAssets/.+\.(fbx|prefab)\z"));
            Require(Regex.IsMatch(target, @"\AAssets/ProjectFilesStaging/[A-Za-z][A-Za-z0-9_-]{0,63}\.prefab\z"));
            Require(!string.Equals(path, target, StringComparison.OrdinalIgnoreCase));
            Require(PrefabStageUtility.GetCurrentPrefabStage() == null);
            Fresh(target);
            var src = AssetDatabase.LoadAssetAtPath<GameObject>(path);
            Require(src && Allowed(src));
            var active = SceneManager.GetActiveScene();
            Require(active.IsValid() && active.isLoaded && active.path.EndsWith(".unity", StringComparison.Ordinal) && SceneManager.sceneCount == 1);
        }

        static object Create(JObject q, string path, string guid)
        {
            var id = Field(q, "plan_id");
            var ticket = Field(q, "ticket");
            Require(Enabled && Flag(q, "confirm") && Field(q, "guid") == guid);
            Require(Regex.IsMatch(id, @"\A[a-f0-9]{32}\z"));
            Require(Pending.TryGetValue(ticket, out var lease) && Pending.Remove(ticket));
            Require(lease.end > EditorApplication.timeSinceStartup && lease.key == Key(q, guid));
            ValidateStage(q, path);
            var target = Field(q, "target");
            var src = AssetDatabase.LoadAssetAtPath<GameObject>(path);
            bool variant = Flag(q, "variant"), box = Flag(q, "box_collider"), lod = Flag(q, "lod_group");
            var active = SceneManager.GetActiveScene();
            bool wasDirty = active.isDirty;
            // SaveAsPrefabAsset can overwrite. It receives only an unpredictable
            // private scratch path, never the caller's destination. Publish with
            // fail-if-present semantics. Any ambiguity stops for manual inspection.
            var scratch = Stage + "Build_" + Guid.NewGuid().ToString("N") + ".prefab";
            var preview = EditorSceneManager.NewPreviewScene();
            bool restored = false;
            try
            {
                Require(preview.IsValid() && preview.isLoaded && preview != active);
                var go = PrefabUtility.InstantiatePrefab(src, preview) as GameObject;
                Require(go && go.scene == preview);
                if (!variant)
                    PrefabUtility.UnpackPrefabInstance(go, PrefabUnpackMode.Completely, InteractionMode.AutomatedAction);
                Configure(go, box, lod);
                Require(Validate(q, path) == guid);
                Fresh(target);
                Fresh(scratch);
                var saved = PrefabUtility.SaveAsPrefabAsset(go, scratch, out bool ok);
                Require(ok);
                Verify(saved, src, variant, box, lod);
            }
            finally
            {
                restored = EditorSceneManager.ClosePreviewScene(preview);
            }
            Require(restored && SceneManager.GetActiveScene() == active && active.isDirty == wasDirty);
            var scratchGuid = AssetDatabase.AssetPathToGUID(scratch);
            var hash = Hash(scratch);
            var meta = Hash(scratch + ".meta", scratchGuid);
            Require(!string.IsNullOrEmpty(scratchGuid) && scratchGuid != guid && Validate(q, path) == guid);
            Fresh(target);
            File.Copy(Physical(scratch), Physical(target), false);
            EmptyPath(target + ".meta");
            Require(Hash(target) == hash);
            AssetDatabase.ImportAsset(target, ImportAssetOptions.ForceSynchronousImport);
            var targetGuid = AssetDatabase.AssetPathToGUID(target);
            Require(!string.IsNullOrEmpty(targetGuid) && targetGuid != guid && targetGuid != scratchGuid &&
                    AssetDatabase.GUIDToAssetPath(targetGuid) == target);
            Verify(AssetDatabase.LoadAssetAtPath<GameObject>(target), src, variant, box, lod);
            Require(AssetDatabase.AssetPathToGUID(scratch) == scratchGuid && Hash(scratch) == hash &&
                    Hash(scratch + ".meta") == meta && AssetDatabase.DeleteAsset(scratch));
            Require(Validate(q, path) == guid && SceneManager.GetActiveScene() == active && active.isDirty == wasDirty);
            var published = AssetDatabase.LoadAssetAtPath<GameObject>(target);
            Verify(published, src, variant, box, lod);
            Require(Hash(target) == hash && AssetDatabase.AssetPathToGUID(target) == targetGuid);
            var data = Receipt(q, guid, "created");
            data["box_collider"] = published.GetComponent<BoxCollider>() != null;
            // Unity returns a non-null managed proxy for some missing components.
            var lodGroup = published.GetComponent<LODGroup>();
            data["lod_count"] = lodGroup ? lodGroup.lodCount : 0;
            data["target"] = target;
            data["target_kind"] = variant ? "Variant" : "Regular";
            data["target_guid"] = targetGuid;
            data["target_sha256"] = Hash(target);
            data["target_meta_sha256"] = Hash(target + ".meta", targetGuid);
            data["restored"] = restored;
            data["plan_id"] = id;
            return new SuccessResponse("New prefab created", data);
        }

        public static object HandleCommand(JObject parameters)
        {
            try
            {
                string json = Field(parameters, "request");
                Require(json.Length <= 4096);
                var q = JObject.Parse(json, new JsonLoadSettings { DuplicatePropertyNameHandling = DuplicatePropertyNameHandling.Error });
                string op = Field(q, "operation");
                Require(op == "inventory" || op == "preflight" || (op == "create" && Enabled));
                string path = Field(q, "path");
                var guid = Validate(q, path);
                if (op == "inventory" || op == "preflight") return Inventory(q, path, guid);
                if (op == "create") return Create(q, path, guid);
            }
            catch (Exception) { /* Never leak paths, serialized data, or exception messages. */ }
            return new ErrorResponse("Asset request unconfirmed. Inspect the selected project before retrying.");
        }
    }
}
