using System.Security.Cryptography;
using System.Globalization;
using System.Text.Json;
using System.Xml.Linq;

static class Quality
{
    public sealed record Issue(string Code, string Measure, int Page, string Detail);
    public sealed record Result(List<Issue> Issues, bool ReferenceCompared);

    public static Result Inspect(XDocument score, string? reference, string? sourcePdf)
    {
        var root = score.Root!;
        var ns = root.Name.Namespace;
        var issues = new List<Issue>();
        var pages = new List<List<(string Number, int Heads)>> { new() };
        var open = new Dictionary<(string Staff, string Number), (string Measure, int Page)>();
        foreach (var part in root.Elements(ns + "part"))
        {
            foreach (var measure in part.Elements(ns + "measure"))
            {
                if (pages[^1].Count != 0 && measure.Elements(ns + "print").Any(x => (string?)x.Attribute("new-page") == "yes"))
                    pages.Add(new());
                var number = (string?)measure.Attribute("number") ?? "?";
                pages[^1].Add((number, measure.Elements(ns + "note").Count(n => n.Element(ns + "pitch") is not null)));
                foreach (var direction in measure.Elements(ns + "direction"))
                {
                    var staff = direction.Element(ns + "staff")?.Value ?? "1";
                    foreach (var shift in direction.Elements(ns + "direction-type").Elements(ns + "octave-shift"))
                    {
                        var key = (staff, (string?)shift.Attribute("number") ?? "1");
                        switch ((string?)shift.Attribute("type"))
                        {
                            case "up":
                            case "down":
                                if (open.TryGetValue(key, out var previous))
                                    issues.Add(new("OCTAVE_NO_STOP", previous.Measure, previous.Page, $"譜表 {staff} 的八度記號已重新開始，前一個未結束。"));
                                open[key] = (number, pages.Count);
                                break;
                            case "stop":
                                if (!open.Remove(key))
                                    issues.Add(new("OCTAVE_NO_START", number, pages.Count, $"譜表 {staff} 的八度結束記號找不到起點。"));
                                break;
                            // A continuation is layout information. Do not guess an endpoint.
                        }
                    }
                }
            }
        }
        foreach (var entry in open)
            issues.Add(new("OCTAVE_NO_STOP", entry.Value.Measure, entry.Value.Page, $"譜表 {entry.Key.Staff} 的八度記號缺少結束。"));

        if (reference is null) return new(issues, false);
        try
        {
            var info = new FileInfo(reference);
            if (info.Length > 1024 * 1024) throw new InvalidDataException("超過 1 MiB。");
            using var doc = JsonDocument.Parse(File.ReadAllText(reference));
            var payload = doc.RootElement;
            var schema = payload.GetProperty("schema").GetString();
            if (schema is not ("score2audio-noteheads-v1" or "score2audio-review-v2")) throw new InvalidDataException("版本不符。");
            if (schema == "score2audio-review-v2" && sourcePdf is null)
                throw new InvalidDataException("v0.3 向量對照需要原 PDF；MusicXML 輸入請加 --source-pdf。");
            if (sourcePdf is not null)
            {
                using var stream = File.OpenRead(sourcePdf);
                var hash = Convert.ToHexString(SHA256.HashData(stream));
                if (!hash.Equals(payload.GetProperty("sourceSha256").GetString(), StringComparison.OrdinalIgnoreCase))
                    throw new InvalidDataException("對照檔與輸入的 PDF 不相符。");
            }
            var expected = payload.GetProperty("pages").EnumerateArray().Select(x => x.EnumerateArray().Select(y => y.GetInt32()).ToArray()).ToArray();
            if (expected.Length == 0 || expected.Any(p => p.Length == 0 || p.Any(n => n < 0)))
                throw new InvalidDataException("對照資料沒有有效的小節。");
            if (schema == "score2audio-review-v2")
            {
                InspectVector(score, pages, expected, payload, issues);
                return new(issues, true);
            }
            if (pages.Count != expected.Length)
                issues.Add(new("PAGE_COUNT", "-", 0, $"來源 {expected.Length} 頁；MusicXML 有 {pages.Count} 頁。"));
            for (var p = 0; p < Math.Min(pages.Count, expected.Length); p++)
            {
                var page = pages[p];
                if (page.Count != expected[p].Length)
                {
                    issues.Add(new("MEASURE_COUNT", "-", p + 1, $"來源 {expected[p].Length} 小節；MusicXML 有 {page.Count} 小節；此頁不逐小節比對。"));
                    continue;
                }
                for (var m = 0; m < page.Count; m++)
                    if (page[m].Heads != expected[p][m])
                        issues.Add(new("NOTE_HEAD_COUNT", page[m].Number, p + 1, $"來源 {expected[p][m]} 個；辨識 {page[m].Heads} 個。"));
            }
        }
        catch (Exception e) when (e is JsonException or InvalidOperationException or KeyNotFoundException or FormatException or InvalidDataException or IOException or UnauthorizedAccessException)
        {
            issues.Add(new("INVALID_REFERENCE", "-", 0, "無法使用音頭對照：" + e.Message));
            return new(issues, false);
        }
        return new(issues, true);
    }
    static void InspectVector(XDocument score, List<List<(string Number, int Heads)>> pages,
        int[][] expected, JsonElement payload, List<Issue> issues)
    {
        var fromPdf = expected.SelectMany((p, page) => p.Select(n => (Heads:n, Page:page + 1))).ToArray();
        var actual = pages.SelectMany(p => p).ToArray();
        var bars = Review.Measures(score);
        var ns = score.Root!.Name.Namespace;
        if (fromPdf.Length != actual.Length)
        {
            issues.Add(new("TOTAL_MEASURE_COUNT", "-", 0, $"原譜 {fromPdf.Length} 小節；MusicXML {actual.Length} 小節。略過直接按序比對。"));
            var merged = UniqueMergedPairs(fromPdf.Select(p => p.Heads).ToArray(), actual.Select(p => p.Heads).ToArray());
            if (merged is not null)
                foreach (var (first, candidate) in merged)
                    issues.Add(new("MERGED_MEASURE_CANDIDATE", (first+1).ToString(CultureInfo.InvariantCulture),
                        fromPdf[first].Page, $"原譜第 {first+1}–{first+2} 個小節的音頭數合計等於 MusicXML 第 {candidate+1} 個小節；疑似小節線漏辨。"));
        }
        else
        {
            // MusicXML page breaks are optional. Keep using physical source pages in warnings.
            // Require consistent explicit page boundaries when the recognizer supplied them.
            bool comparable = pages.Count == 1 || pages.Select(p => p.Count).SequenceEqual(expected.Select(p => p.Length));
            if (!comparable)
                issues.Add(new("PAGE_LAYOUT_MISMATCH", "-", 0, "顯式換頁與原譜不一致；不按序比對音頭或速度位置。"));
            else
                for (int i = 0; i < fromPdf.Length; i++)
                    if (actual[i].Heads != fromPdf[i].Heads)
                        issues.Add(new("NOTE_HEAD_COUNT", actual[i].Number, fromPdf[i].Page, $"原譜第 {i+1} 個小節 {fromPdf[i].Heads} 個音頭；MusicXML {actual[i].Heads} 個。"));
        }
        if (!payload.TryGetProperty("tempoCandidates", out var tempi))
            return;
        bool aligned = fromPdf.Length == actual.Length &&
            (pages.Count == 1 || pages.Select(p => p.Count).SequenceEqual(expected.Select(p => p.Length)));
        foreach (var t in tempi.EnumerateArray())
        {
            int ordinal = t.GetProperty("ordinal").GetInt32();
            int bpm = t.GetProperty("quarterBpm").GetInt32();
            if (ordinal < 1 || ordinal > fromPdf.Length || bpm < 15 || bpm > 600)
                throw new InvalidDataException("速度候選的位置或數值無效。");
            IEnumerable<XElement> scope = aligned ? [bars[ordinal - 1]] : bars;
            bool match = scope.Any(m => m.Descendants(ns + "sound").Any(s => EqualsBpm((string?)s.Attribute("tempo"), bpm)) ||
                m.Descendants(ns + "metronome").Any(x => x.Element(ns + "beat-unit")?.Value == "quarter" &&
                     x.Element(ns + "beat-unit-dot") is null && EqualsBpm(x.Element(ns + "per-minute")?.Value, bpm)));
            if (!match)
                issues.Add(new("TEMPO_MARK_REVIEW", ordinal.ToString(CultureInfo.InvariantCulture), fromPdf[ordinal-1].Page,
                    $"原譜第 {ordinal} 個小節疑似有 ♩＝{bpm}；MusicXML {(aligned ? "該節" : "全曲")}未見同值，請確認數值及起拍。"));
        }
    }

    // Return candidates only if every count is explained by exactly one monotonic pairing.
    // Do not infer a merge using zero-note bars or when there are several possible paths.
    static List<(int First, int Candidate)>? UniqueMergedPairs(int[] src, int[] observed)
    {
        int m = src.Length, n = observed.Length, diff = m - n;
        if (diff is < 1 or > 16 || n > 4096) return null;
        var paths = new byte[n+1, diff+1];
        paths[n,diff] = 1;
        for (int j = n-1; j >= 0; j--)
            for (int d = 0; d <= diff; d++)
            {
                int i = j+d;
                int count = src[i] == observed[j] ? paths[j+1,d] : 0;
                if (d < diff && src[i] > 0 && src[i+1] > 0 && (long)src[i]+src[i+1] == observed[j])
                    count += paths[j+1,d+1];
                paths[j,d] = (byte)Math.Min(2,count);
            }
        if (paths[0,0] != 1) return null;
        int delta = 0;
        var result = new List<(int First, int Candidate)>();
        for (int j = 0; j < n; j++)
        {
            int i = j+delta;
            if (src[i] == observed[j] && paths[j+1,delta] == 1) continue;
            result.Add((i,j));
            delta++;
        }
        return result;
    }

    static bool EqualsBpm(string? value, int bpm) =>
        decimal.TryParse(value, NumberStyles.Float, CultureInfo.InvariantCulture, out var actual) && actual == bpm;
}
