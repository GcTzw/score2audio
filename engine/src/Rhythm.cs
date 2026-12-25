using System.Xml.Linq;

static class Rhythm
{
    readonly record struct Ratio(int Actual, int Normal);
    sealed record Pulse(XElement Element, Ratio? Ratio, bool Start, bool Stop, string Type, int Dots);
    public sealed record Scan(bool NeedsPreflight, List<Quality.Issue> Advisories);

    public static Scan Inspect(XDocument score)
    {
        var ns = score.Root!.Name.Namespace;
        var advisories = new List<Quality.Issue>();
        bool needs = score.Descendants(ns+"time-modification").Any() || score.Descendants(ns+"tuplet").Any();
        if (!needs) return new(false, advisories);
        int page=1, ordinal=0;
        foreach (var m in Review.Measures(score))
        {
            ordinal++;
            if (ordinal>1 && m.Elements(ns+"print").Any(p=>(string?)p.Attribute("new-page")=="yes")) page++;
            var label=(string?)m.Attribute("number")??"?";
            var groups=m.Elements(ns+"note")
                .Where(n=>n.Element(ns+"chord") is null && n.Element(ns+"grace") is null
                          && ((string?)n.Attribute("print-object"))!="no")
                .GroupBy(n=>( Staff:(string?)n.Element(ns+"staff")??"1", Voice:(string?)n.Element(ns+"voice")??"1"));
            foreach (var group in groups)
            {
                var elems=group.Select(n=>
                {
                    var tm=n.Element(ns+"time-modification");
                    Ratio? r=tm is not null && int.TryParse((string?)tm.Element(ns+"actual-notes"), out int ac) &&
                        int.TryParse((string?)tm.Element(ns+"normal-notes"), out int no) ? new(ac,no) : null;
                    var marks=n.Elements(ns+"notations").Elements(ns+"tuplet");
                    return new Pulse(n,r,marks.Any(x=>(string?)x.Attribute("type")=="start"),
                        marks.Any(x=>(string?)x.Attribute("type")=="stop"),(string?)n.Element(ns+"type")??"",
                        n.Elements(ns+"dot").Count());
                }).ToArray();
                // A deliberately narrow warning: after a marked 3:2 group closes,
                // a contiguous uniform-looking run still carries 3:2, has no
                // markers, and is not a whole multiple of three. Valid unusual
                // engraving can do this; the MuseScore load, not this, gates.
                for (int i=0;i<elems.Length-1;i++)
                {
                    var prev=elems[i];
                    if (!prev.Stop || prev.Ratio!=new Ratio(3,2)) continue;
                    int j=i+1;
                    while (j<elems.Length && elems[j].Ratio==prev.Ratio && !elems[j].Start && !elems[j].Stop) j++;
                    if (j-i-1<1 || (j-i-1)%3==0) continue;
                    var first=elems[i+1];
                    if (first.Type=="" || elems.Skip(i+1).Take(j-i-1).Any(x=>x.Type!=first.Type || x.Dots!=first.Dots ||
                        x.Element.Element(ns+"time-modification")?.Element(ns+"normal-type") is not null)) continue;
                    advisories.Add(new("TUPLET_SCOPE_REVIEW",label,page,$"第 {ordinal} 個小節，譜表 {group.Key.Staff}／聲線 {group.Key.Voice}：三連音標記已結束，後面仍接 {j-i-1} 個同形音保留 3:2；請對照原譜分組。這不是自動修正。"));
                }
            }
        }
        return new(needs,advisories);
    }
}
