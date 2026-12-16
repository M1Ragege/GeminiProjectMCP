// Optional Editor-only MCP for Unity tool. Requires com.unity.ugui.
// Reads one existing Overlay Canvas. Never opens a scene, renders, edits or resizes.
using System;
using System.Collections.Generic;
using MCPForUnity.Editor.Helpers;
using MCPForUnity.Editor.Tools;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;
using UnityEngine.UI;

namespace ProjectFiles.Editor
{
    [McpForUnityTool("project_files_ui", Description = "Current Overlay Canvas geometry. No Game View or scene changes.")]
    public static class ProjectFilesUI
    {
        public sealed class Parameters
        {
            [ToolParameter("JSON with version, assets, scene, canvas GameObject instance ID and request nonce.")]
            public string request { get; set; }
        }

        static void Require(bool ok)
        {
            if (!ok) throw new ArgumentException();
        }

        static float[] XY(Vector2 v) => new[] { v.x, v.y };
        static float[] Box(Rect r) => new[] { r.xMin, r.yMin, r.xMax, r.yMax };

        // Never resolve a caller-supplied ID across other scenes or load a persistent asset.
        static Canvas Locate(Scene scene, int id)
        {
            Require(scene.rootCount <= 100000);
            var pending = new Stack<GameObject>(scene.GetRootGameObjects());
            int visited = 0;
            while (pending.Count > 0)
            {
                var item = pending.Pop();
                if (item.GetInstanceID() == id) return item.GetComponent<Canvas>();
                var t = item.transform;
                Require(++visited + pending.Count + t.childCount <= 100000);
                for (int i = 0; i < t.childCount; i++) pending.Push(t.GetChild(i).gameObject);
            }
            return null;
        }

        static string Fit(ContentSizeFitter.FitMode mode)
        {
            switch (mode)
            {
                case ContentSizeFitter.FitMode.Unconstrained: return "free";
                case ContentSizeFitter.FitMode.MinSize: return "minimum";
                case ContentSizeFitter.FitMode.PreferredSize: return "preferred";
                default: throw new ArgumentException();
            }
        }

        static int Inside(RectTransform t, RectTransform root) =>
            t && t.IsChildOf(root) ? t.gameObject.GetInstanceID() : 0;

        static void Components(GameObject go, RectTransform root, Dictionary<string, object> row)
        {
            var graphic = go.GetComponent<Graphic>();
            row["graphic"] = graphic && graphic.enabled;
            var clip = go.GetComponent<RectMask2D>();
            var mask = go.GetComponent<Mask>();
            row["mask"] = (clip && clip.enabled) || (mask && mask.enabled);
            // TMP is optional. Read only the three known metrics of the package
            // type, never a user-supplied property, string or preferred-size getter.
            if (graphic && graphic.enabled && graphic.GetType().FullName == "TMPro.TextMeshProUGUI")
            {
                var type = graphic.GetType();
                Require(type.Assembly.GetName().Name == "Unity.TextMeshPro");
                row["tmp"] = new {
                    font = (float)type.GetProperty("fontSize").GetValue(graphic),
                    overflow = (bool)type.GetProperty("isTextOverflowing").GetValue(graphic),
                    cut = (bool)type.GetProperty("isTextTruncated").GetValue(graphic)
                };
            }
            var group = go.GetComponent<LayoutGroup>();
            if (group && group.enabled)
            {
                if (group is GridLayoutGroup)
                    row["group"] = new { kind = "grid", control = new[] { true, true } };
                else if (group is HorizontalOrVerticalLayoutGroup linear)
                {
                    Require(group is HorizontalLayoutGroup || group is VerticalLayoutGroup);
                    row["group"] = new {
                        kind = group is HorizontalLayoutGroup ? "horizontal" : "vertical",
                        control = new[] { linear.childControlWidth, linear.childControlHeight }
                    };
                }
                else throw new ArgumentException();
            }
            var fitter = go.GetComponent<ContentSizeFitter>();
            if (fitter && fitter.enabled)
                row["fitter"] = new[] { Fit(fitter.horizontalFit), Fit(fitter.verticalFit) };
            var scroll = go.GetComponent<ScrollRect>();
            if (scroll && scroll.enabled)
                row["scroll"] = new {
                    viewport = scroll.viewport ? Inside(scroll.viewport, root) : go.GetInstanceID(),
                    content = Inside(scroll.content, root),
                    axes = new[] { scroll.horizontal, scroll.vertical }
                };
        }

        static void Children(RectTransform root, RectTransform parent, int owner, List<object> rows)
        {
            Require(parent.childCount <= 64 - rows.Count);
            for (int i = 0; i < parent.childCount; i++)
            {
                var rect = parent.GetChild(i) as RectTransform;
                Require(rect && rows.Count < 64 && !rect.GetComponent<Canvas>()
                        && rect.localScale == Vector3.one && rect.localRotation == Quaternion.identity);
                var go = rect.gameObject;
                var corners = new Vector3[4];
                rect.GetWorldCorners(corners);
                Vector2 lo = RectTransformUtility.WorldToScreenPoint(null, corners[0]);
                Vector2 hi = RectTransformUtility.WorldToScreenPoint(null, corners[2]);
                var row = new Dictionary<string, object> {
                    ["id"] = go.GetInstanceID(), ["parent"] = owner,
                    ["active"] = go.activeInHierarchy,
                    ["anchor_min"] = XY(rect.anchorMin), ["anchor_max"] = XY(rect.anchorMax),
                    ["position"] = XY(rect.anchoredPosition), ["pivot"] = XY(rect.pivot),
                    ["size_delta"] = XY(rect.sizeDelta), ["box"] = new[] { lo.x, lo.y, hi.x, hi.y }
                };
                Components(go, root, row);
                rows.Add(row);
                Children(root, rect, go.GetInstanceID(), rows);
            }
        }

        // Scan the whole canvas on the editor thread. Bound the examples, not the layout.
        static object Analyze(RectTransform root, int w, int h, Rect safe, float minText, int limit)
        {
            var counts = new Dictionary<string,int>();
            var examples = new List<object>();
            var components = new Dictionary<string,int>();
            var pending = new Stack<(Transform node, Rect? mask)>();
            var graphics = new Dictionary<int,List<Rect>>();
            var corners = new Vector3[4];
            int total = 0, inspected = 0, nested = 0, rotated = 0, scaled = 0, skipped = 0;
            int issues = 0, pairs = 0, visited = 0;
            bool overlapLimited = false;
            void Count(Dictionary<string,int> table, string key)
            {
                table.TryGetValue(key, out var value);
                table[key] = value + 1;
            }
            bool Outside(Rect a, Rect b) => a.xMin < b.xMin - .01f || a.yMin < b.yMin - .01f ||
                                            a.xMax > b.xMax + .01f || a.yMax > b.yMax + .01f;
            Rect Clip(Rect a, Rect b) => Rect.MinMaxRect(Mathf.Max(a.xMin,b.xMin),Mathf.Max(a.yMin,b.yMin),
                                                      Mathf.Min(a.xMax,b.xMax),Mathf.Min(a.yMax,b.yMax));
            void Push(Transform parent, Rect? mask)
            {
                Require(parent.childCount + pending.Count + visited <= 100000);
                for (int i=parent.childCount-1; i>=0; --i) pending.Push((parent.GetChild(i),mask));
            }
            Push(root, null);
            var screen = new Rect(0,0,w,h);
            while (pending.Count > 0)
            {
                var (node,mask) = pending.Pop();
                visited++;
                if (!(node is RectTransform t)) { skipped++; Push(node,mask); continue; }
                total++;
                var go = t.gameObject;
                if (go.GetComponent<Canvas>()) nested++;
                if (t.localScale != Vector3.one) scaled++;
                if (t.localRotation != Quaternion.identity) rotated++;
                if (!go.activeInHierarchy) { Push(node,mask); continue; }
                inspected++;
                t.GetWorldCorners(corners);
                var lo = new Vector2(float.PositiveInfinity,float.PositiveInfinity);
                var hi = new Vector2(float.NegativeInfinity,float.NegativeInfinity);
                foreach (var point in corners)
                {
                    var p = RectTransformUtility.WorldToScreenPoint(null,point);
                    lo = Vector2.Min(lo,p);
                    hi = Vector2.Max(hi,p);
                }
                var box = Rect.MinMaxRect(lo.x, lo.y, hi.x, hi.y);
                Require(lo.sqrMagnitude < 1e20f && hi.sqrMagnitude < 1e20f);
                void Flag(string kind)
                {
                    Count(counts,kind); issues++;
                    if (examples.Count < limit) examples.Add(new {kind, id=go.GetInstanceID(), box=Box(box)});
                }
                var graphic = go.GetComponent<Graphic>();
                var maskComponent = go.GetComponent<Mask>();
                var clipComponent = go.GetComponent<RectMask2D>();
                var isMask = (maskComponent && maskComponent.isActiveAndEnabled) ||
                             (clipComponent && clipComponent.isActiveAndEnabled);
                if (isMask) Count(components,"mask");
                if (go.GetComponent<LayoutGroup>()) Count(components,"group");
                if (go.GetComponent<ContentSizeFitter>()) Count(components,"fitter");
                var scroll = go.GetComponent<ScrollRect>();
                if (scroll && scroll.enabled)
                {
                    Count(components,"scroll");
                    if (!scroll.content) Flag("scroll_missing_content");
                    if (!scroll.horizontal && !scroll.vertical) Flag("scroll_axes_disabled");
                }
                if (graphic && graphic.enabled)
                {
                    Count(components,"graphic");
                    if (box.width <= .01f || box.height <= .01f) Flag("empty_or_inverted");
                    if (Outside(box,screen)) Flag("outside_screen");
                    if (Outside(box,safe)) Flag("outside_safe_area");
                    if (mask.HasValue && Outside(box,mask.Value)) Flag("viewport_clipping_risk");
                    var type = graphic.GetType();
                    if (type.FullName == "TMPro.TextMeshProUGUI" && type.Assembly.GetName().Name == "Unity.TextMeshPro")
                    {
                        Count(components,"tmp");
                        float font = (float)type.GetProperty("fontSize").GetValue(graphic);
                        if (font * t.TransformVector(Vector3.up).magnitude < minText) Flag("small_text_risk");
                        if ((bool)type.GetProperty("isTextTruncated").GetValue(graphic)) Flag("tmp_reports_truncation");
                        if ((bool)type.GetProperty("isTextOverflowing").GetValue(graphic)) Flag("tmp_reports_overflow");
                    }
                    var visible = Clip(box,mask.HasValue ? Clip(screen,mask.Value) : screen);
                    if (visible.width > 0 && visible.height > 0)
                    {
                        int parent = t.parent.GetInstanceID();
                        if (!graphics.TryGetValue(parent,out var seen))
                            graphics[parent] = seen = new List<Rect>();
                        foreach (var other in seen)
                        {
                            if (++pairs > 200000) { overlapLimited = true; break; }
                            if (visible.Overlaps(other)) Flag("sibling_overlap_risk");
                        }
                        seen.Add(visible);
                    }
                }
                if (isMask) mask = mask.HasValue ? Clip(mask.Value,box) : box;
                Push(t,mask);
            }
            return new { total, inspected, skipped, nested, scaled, rotated, components, counts,
                         issues, examples, overlapLimited };
        }

        public static object HandleCommand(JObject parameters)
        {
            try
            {
                Require(parameters?["request"]?.Type == JTokenType.String);
                var raw = (string)parameters["request"];
                Require(raw.Length <= 8192);
                var request = JObject.Parse(raw, new JsonLoadSettings {
                    DuplicatePropertyNameHandling = DuplicatePropertyNameHandling.Error
                });
                bool extended = request["version"]?.Type == JTokenType.Integer && (int)request["version"] == 2;
                Require(request.Count == (extended ? 7 : 5) && request["version"]?.Type == JTokenType.Integer
                        && (extended || (int)request["version"] == 1) && request["assets"]?.Type == JTokenType.String
                        && request["scene"]?.Type == JTokenType.String && request["canvas"]?.Type == JTokenType.Integer
                        && request["nonce"]?.Type == JTokenType.String);
                var nonce = (string)request["nonce"];
                Require(nonce.Length == 32 && System.Text.RegularExpressions.Regex.IsMatch(nonce, "^[0-9a-f]{32}$"));
                var scene = SceneManager.GetActiveScene();
                var assets = (string)request["assets"];
                bool playing = Application.isPlaying;
                Require(!EditorApplication.isCompiling && !EditorApplication.isUpdating
                        && EditorApplication.isPlayingOrWillChangePlaymode == playing
                        && scene.IsValid() && scene.isLoaded && scene.path.StartsWith("Assets/", StringComparison.Ordinal)
                        && scene.path.EndsWith(".unity", StringComparison.Ordinal) && scene.path == (string)request["scene"]
                        && string.Equals(assets, Application.dataPath, Application.platform == RuntimePlatform.WindowsEditor
                            ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal));
                int id = (int)request["canvas"];
                var canvas = Locate(scene, id);
                int w = Screen.width, h = Screen.height;
                var safe = Screen.safeArea;
                Require(canvas && canvas.isActiveAndEnabled && canvas.isRootCanvas && canvas.targetDisplay == 0
                        && canvas.renderMode == RenderMode.ScreenSpaceOverlay
                        && canvas.pixelRect == new Rect(0, 0, w, h) && w >= 100 && h >= 100 && w <= 7680 && h <= 7680);
                var root = canvas.transform as RectTransform;
                Require(root && root.rotation == Quaternion.identity);
                var scaler = canvas.GetComponent<CanvasScaler>();
                var info = new {
                    driver = scaler && scaler.enabled ? scaler.uiScaleMode.ToString() : "none",
                    factor = canvas.scaleFactor
                };
                if (extended)
                {
                    int limit = (int)request["limit"];
                    float threshold = (float)request["minText"];
                    Require(limit >= 1 && limit <= 128 && threshold >= 1 && threshold <= 256);
                    var summary = Analyze(root,w,h,safe,threshold,limit);
                    Require(scene == SceneManager.GetActiveScene() && canvas && canvas.gameObject.scene == scene
                        && playing == Application.isPlaying && w == Screen.width && h == Screen.height
                        && safe == Screen.safeArea && info.factor == canvas.scaleFactor);
                    return new SuccessResponse("Overlay UI geometry", new {
                        version=2, nonce, assets, scene=scene.path, canvas=id, playing,
                        screen=new[]{w,h}, safe_area=Box(safe), scaler=info, summary
                    });
                }
                var rects = new List<object>();
                Children(root, root, 0, rects);
                Require(rects.Count > 0 && scene == SceneManager.GetActiveScene() && canvas && canvas.gameObject.scene == scene
                        && playing == Application.isPlaying && w == Screen.width && h == Screen.height
                        && safe == Screen.safeArea && info.factor == canvas.scaleFactor);
                return new SuccessResponse("Project Files Overlay UI", new {
                    version = 1, nonce, assets, scene = scene.path, canvas = id, playing,
                    screen = new[] { w, h }, safe_area = Box(safe), count = rects.Count,
                    layout = new { render_mode = "overlay", scaler = info, rects }
                });
            }
            catch (Exception)
            {
                return new ErrorResponse("UI snapshot unavailable. Check active scene, root Overlay Canvas, transforms, size and companion version.");
            }
        }
    }
}
