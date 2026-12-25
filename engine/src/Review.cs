using System.Globalization;
using System.Xml.Linq;

static class Review
{
    internal static XElement[] Measures(XDocument score)
    {
        var ns = score.Root!.Name.Namespace;
        return score.Root!.Element(ns + "part")!.Elements(ns + "measure").ToArray();
    }

    public static List<Quality.Issue> Compare(XDocument a, XDocument b)
    {
        var aa = Measures(a); var bb = Measures(b);
        var issues = new List<Quality.Issue>();
        if (aa.Length != bb.Length)
        {
            issues.Add(new("ENGINE_BAR_COUNT", "-", 0, $"主辨識 {aa.Length} 小節，第二來源 {bb.Length} 小節；不直接按序比音符。請先用原譜定位差異。"));
            return issues;
        }
        var x = aa[0].Name.Namespace; var y = bb[0].Name.Namespace;
        if (!aa.Select(m => (string?)m.Attribute("number")).SequenceEqual(bb.Select(m => (string?)m.Attribute("number"))))
        {
            issues.Add(new("ENGINE_BAR_NUMBERING", "-", 0, "兩份小節編號不一致；略過逐節比對，避免整首錯位。"));
            return issues;
        }
        decimal da = 1, db = 1; int page = 1;
        for (int i = 0; i < aa.Length; i++)
        {
            if (i > 0 && aa[i].Elements(x + "print").Any(p => (string?)p.Attribute("new-page") == "yes")) page++;
            var number = (string?)aa[i].Attribute("number") ?? "?";
            var la = Events(aa[i], x, ref da);
            var lb = Events(bb[i], y, ref db);
            if (!la.SequenceEqual(lb))
                issues.Add(new("ENGINE_NOTE_DISAGREEMENT", number, page, $"第 {i+1} 個小節的音高／起拍／時值／譜表不同（{la.Count} 對 {lb.Count} 個音）；請對照原譜，不能判定哪份正確。"));
        }
        return issues;
    }

    static List<(decimal Onset, decimal Duration, decimal Pitch, string Staff, bool Grace)> Events(XElement measure, XNamespace ns, ref decimal divisions)
    {
        var result = new List<(decimal, decimal, decimal, string, bool)>();
        decimal t = 0, previous = 0;
        string? Text(XElement e, string field) => e.Element(ns + field)?.Value;
        decimal Num(string? text, decimal fallback = 0) => decimal.TryParse(text, NumberStyles.Float, CultureInfo.InvariantCulture, out var n) && Math.Abs(n) < 1_000_000 ? n : fallback;
        foreach (var e in measure.Elements())
        {
            var dur = Math.Round(Num(Text(e, "duration")) / divisions, 10);
            switch (e.Name.LocalName)
            {
                case "attributes":
                    divisions = Math.Max(1, Num(Text(e, "divisions"), divisions));
                    break;
                case "backup": t -= dur; break;
                case "forward": t += dur; break;
                case "note":
                    bool chord = e.Element(ns + "chord") is not null, grace = e.Element(ns + "grace") is not null;
                    if (e.Element(ns + "pitch") is XElement p)
                    {
                        var step = Text(p, "step") switch { "C" => 0, "D" => 2, "E" => 4, "F" => 5, "G" => 7, "A" => 9, "B" => 11, _ => -100 };
                        result.Add((Math.Round(chord ? previous : t, 8), Math.Round(dur, 8),
                            12 * (Num(Text(p,"octave")) + 1) + step + Num(Text(p,"alter")), Text(e,"staff") ?? "1", grace));
                    }
                    if (!chord) { previous = t; if (!grace) t += dur; }
                    break;
            }
        }
        result.Sort();
        return result;
    }
}
