using System.Buffers.Binary;
using System.Diagnostics;
using System.Globalization;
using System.IO.Compression;
using System.Text.Json;
using System.Xml;
using System.Xml.Linq;

return await App.Run(args);

static class App
{
    const int MaxXml = 32 * 1024 * 1024;
    const long MaxPdf = 100L * 1024 * 1024;

    public static async Task<int> Run(string[] args)
    {
        if (args.Length == 0 || (args.Length == 1 && args[0] is ("--help" or "-h")))
        {
            Console.WriteLine("score2audio <score.pdf|score.musicxml|score.mxl> [--format mp3|wav] [--tempo 88] [--out DIR] [--audiveris EXE] [--musescore EXE] [--timeout SECONDS] [--pdf-dpi 300|350|400] [--reference-counts JSON] [--source-pdf PDF] [--compare-score MUSICXML] [--review-only] [--strict]");
            return args.Length == 0 ? 2 : 0;
        }
        string? job = null;
        var report = new Dictionary<string, object?>
        {
            ["status"] = "running",
            ["reviewStatus"] = "unverified",
            ["reviewNote"] = "核對音高、節奏、全部頁面、反覆及跳段；成功只代表轉換完成。",
        };
        var clock = Stopwatch.StartNew();
        using var cancel = new CancellationTokenSource();
        ConsoleCancelEventHandler interrupt = (_, e) => { e.Cancel = true; cancel.Cancel(); };
        Console.CancelKeyPress += interrupt;
        int code;
        try
        {
            var opt = Parse(args);
            var ext = Path.GetExtension(opt.Input).ToLowerInvariant();
            var isPdf = ext == ".pdf";
            var info = new FileInfo(opt.Input);
            if (!info.Exists || info.Length == 0) throw new Stop(2, "輸入檔不存在或內容為空。");
            if (isPdf)
            {
                if (info.Length > MaxPdf) throw new Stop(2, "PDF 超過 100 MiB 上限。");
                using var pdf = info.OpenRead();
                var header = new byte[5];
                if (pdf.ReadAtLeast(header, 5, false) < 5) throw new Stop(2, "PDF 檔頭不完整。");
                if (!header.AsSpan().SequenceEqual("%PDF-"u8)) throw new Stop(2, "輸入並非標準 PDF。");
            }
            else if (info.Length > MaxXml) throw new Stop(2, "樂譜檔超過 32 MiB 上限。");

            string? audiveris = isPdf ? Locate(opt.Audiveris, "SCORE2AUDIO_AUDIVERIS", "Audiveris", "audiveris") : null;
            var musescore = opt.ReviewOnly ? null : Locate(opt.MuseScore, "SCORE2AUDIO_MUSESCORE", "MuseScore4", "MuseScore", "mscore", "musescore4", "musescore");
            job = Path.Combine(opt.Root, DateTime.UtcNow.ToString("yyyyMMdd-HHmmss", CultureInfo.InvariantCulture) + "-" + Guid.NewGuid().ToString("N")[..12]);
            Directory.CreateDirectory(job);
            report["source"] = Path.GetFileName(opt.Input);
            report["format"] = opt.Format;
            report["requestedFallbackTempo"] = opt.Tempo;
            report["pdfDpi"] = isPdf ? opt.PdfDpi : null;
            report["engines"] = new { audiveris = audiveris is null ? null : Path.GetFileName(audiveris), musescore = musescore is null ? null : Path.GetFileName(musescore) };

            var scorePath = opt.Input;
            if (audiveris is not null)
            {
                var omr = Path.Combine(job, "omr");
                Directory.CreateDirectory(omr);
                Console.Error.WriteLine("讀譜中…");
                await Engine(audiveris, ["-batch", "-constant", $"org.audiveris.omr.image.ImageLoading.pdfResolution={opt.PdfDpi}", "-transcribe", "-export", "-output", omr, "--", opt.Input], job, "audiveris", opt.Timeout, 4, cancel.Token);
                var scores = Directory.EnumerateFiles(omr, "*", SearchOption.AllDirectories)
                    .Where(p => Path.GetExtension(p).ToLowerInvariant() is ".mxl" or ".musicxml" or ".xml").ToArray();
                if (scores.Length != 1) throw new Stop(4, $"預期輸出 1 首曲子，實際找到 {scores.Length} 份樂譜。請檢查讀譜日誌。");
                scorePath = scores[0];
            }
            cancel.Token.ThrowIfCancellationRequested();
            var (score, count) = ReadScore(scorePath);
            report["measureCount"] = count;
            score.Save(Path.Combine(job, "recognized.musicxml"));
            report["recognizedScore"] = "recognized.musicxml";
            var rhythm = Rhythm.Inspect(score);
            report["rhythmAdvisories"] = rhythm.Advisories;
            report["rhythmPreflight"] = rhythm.NeedsPreflight ? "not_run" : "not_needed";
            if (rhythm.Advisories.Count > 0)
                Console.Error.WriteLine($"有 {rhythm.Advisories.Count} 項三連音分組需核對；另見節奏提醒。");
            var audit = Quality.Inspect(score, opt.ReferenceCounts, isPdf ? opt.Input : opt.SourcePdf);
            if (opt.CompareScore is not null)
            {
                var (other, _) = ReadScore(opt.CompareScore);
                audit.Issues.AddRange(Review.Compare(score, other));
            }
            report["qualityIssues"] = audit.Issues;
            report["referenceCompared"] = audit.ReferenceCompared;
            report["qualityIssueCount"] = audit.Issues.Count;
            if (audit.Issues.Count > 0)
                Console.Error.WriteLine($"偵測到 {audit.Issues.Count} 項辨識疑點。詳見 report.json。");
            if (opt.ReviewOnly)
            {
                report["status"] = "reviewed";
                int reviewExit = WriteReview(report, job, clock, interrupt, opt.Strict && audit.Issues.Count > 0 ? 4 : 0);
                Console.WriteLine(Path.Combine(job, "report.json"));
                return reviewExit;
            }
            if (opt.Strict && audit.Issues.Count > 0) throw new Stop(4, "嚴格模式：有辨識疑點，保留 MusicXML 並停止音訊輸出。");
            report["repeatAndJumpReview"] = "未自動驗證演奏順序；請對照 PDF。";
            report["fallbackTempoApplied"] = ApplyTempo(score, opt.Tempo);
            var playback = Path.Combine(job, "playback.musicxml");
            score.Save(playback);
            if (rhythm.NeedsPreflight)
            {
                var midi = Path.Combine(job, "rhythm-check.partial.mid");
                Console.Error.WriteLine("先檢查帶連音群的樂譜能否建立播放事件…");
                try
                {
                    await Engine(musescore!, ["-o", midi, playback], job, "rhythm-preflight", opt.Timeout, 4, cancel.Token);
                    ValidateMidi(midi);
                    File.Move(midi, Path.Combine(job,"rhythm-check.mid"));
                    report["rhythmPreflight"] = "passed";
                }
                catch (Stop failure) when (failure.Code==4)
                {
                    report["rhythmPreflight"] = "blocked";
                    throw new Stop(4, "音訊尚未開始匯出：MuseScore 無法從此譜建立有效的 MIDI 播放事件。請先核對拍點／連音群或閱前置檢查日誌。");
                }
                finally { if (File.Exists(midi)) File.Delete(midi); }
            }
            Console.Error.WriteLine("輸出演奏音檔…");
            var temporary = Path.Combine(job, $"performance.partial.{opt.Format}");
            var final = Path.Combine(job, $"performance.{opt.Format}");
            try
            {
                await Engine(musescore!, ["-o", temporary, playback], job, "musescore", opt.Timeout, 5, cancel.Token);
                cancel.Token.ThrowIfCancellationRequested();
                ValidateAudio(temporary, opt.Format);
                File.Move(temporary, final);
            }
            finally { if (File.Exists(temporary)) File.Delete(temporary); }
            report["audio"] = Path.GetFileName(final);
            report["status"] = "converted";
            Console.WriteLine(final);
            Console.Error.WriteLine("轉換完成；尚未校譜。");
            code = 0;
        }
        catch (OperationCanceledException) { code = 130; report["error"] = "轉換已取消。"; }
        catch (Stop e) { code = e.Code; report["error"] = e.Message; }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException)
        { code = 6; report["error"] = e.Message; }

        Console.CancelKeyPress -= interrupt;
        if (code != 0)
        {
            report["status"] = "failed";
            Console.Error.WriteLine(report["error"]);
        }
        report["exitCode"] = code;
        report["elapsedSeconds"] = Math.Round(clock.Elapsed.TotalSeconds, 2);
        if (job is not null && Directory.Exists(job))
        {
            try { File.WriteAllText(Path.Combine(job, "report.json"), JsonSerializer.Serialize(report, new JsonSerializerOptions { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping })); }
            catch (Exception e) when (e is IOException or UnauthorizedAccessException)
            { Console.Error.WriteLine("無法儲存報告：" + e.Message); if (code == 0) code = 6; }
            if (code != 0) Console.Error.WriteLine("工作資料夾：" + job);
        }
        return code;
    }

    static int WriteReview(Dictionary<string, object?> report, string job, Stopwatch clock, ConsoleCancelEventHandler interrupt, int code)
    {
        report["exitCode"] = code;
        report["elapsedSeconds"] = Math.Round(clock.Elapsed.TotalSeconds, 3);
        var lines = new List<string> { "# Score2Audio 離線校譜", "", "這是疑點清單，不代表樂譜已正確。沒有修改音符或產出音訊。", "" };
        if (report["qualityIssues"] is List<Quality.Issue> issues && issues.Count > 0)
        {
            foreach (var item in issues)
                lines.Add($"- {(item.Page > 0 ? $"第 {item.Page} 頁，" : "")}{item.Code}：{item.Detail}");
        }
        else lines.Add("- 在已啟用的原譜對照範圍內沒有發現疑點。");
        if (report["rhythmAdvisories"] is List<Quality.Issue> advisories)
            foreach (var item in advisories)
                lines.Add($"- 第 {item.Page} 頁，節奏提醒：{item.Detail}");
        lines.Add("- 僅校譜模式不啟動 MuseScore。連音群在匯出時才執行播放前置檢查。");
        if (report["referenceCompared"] is false)
            lines.Add("- 未使用原譜向量對照；不能由此確認音頭、小節線或速度。");
        File.WriteAllLines(Path.Combine(job, "review.md"), lines);
        File.WriteAllText(Path.Combine(job, "report.json"), JsonSerializer.Serialize(report, new JsonSerializerOptions
        { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping }));
        Console.CancelKeyPress -= interrupt;
        return code;
    }

    static Options Parse(string[] args)
    {
        if (args[0].StartsWith("--") || Path.GetExtension(args[0]).ToLowerInvariant() is not (".pdf" or ".mxl" or ".xml" or ".musicxml"))
            throw new Stop(2, "第一個參數須為 PDF 或 MusicXML 樂譜。");
        var d = new Dictionary<string, string>(StringComparer.Ordinal);
        bool strict = false, reviewOnly = false;
        for (int i = 1; i < args.Length; i++)
        {
            if (args[i] == "--review-only" && !reviewOnly) { reviewOnly = true; continue; }
            if (args[i] == "--strict" && !strict) { strict = true; continue; }
            if (i + 1 >= args.Length || args[i] is not ("--format" or "--tempo" or "--timeout" or "--out" or "--audiveris" or "--musescore" or "--pdf-dpi" or "--reference-counts" or "--source-pdf" or "--compare-score") ||
                string.IsNullOrWhiteSpace(args[i + 1]) || args[i+1].StartsWith("--") || !d.TryAdd(args[i], args[i + 1]))
                throw new Stop(2, $"無效、重複或缺值的選項：{args[i]}");
            i++;
        }
        int Number(string key, int fallback, int min, int max)
        {
            if (!d.TryGetValue(key, out var value)) return fallback;
            if (!int.TryParse(value, NumberStyles.None, CultureInfo.InvariantCulture, out var n) || n < min || n > max)
                throw new Stop(2, $"{key} 須為 {min}–{max} 的整數。");
            return n;
        }
        var format = d.GetValueOrDefault("--format", "mp3").ToLowerInvariant();
        if (format is not ("mp3" or "wav")) throw new Stop(2, "格式須為 mp3 或 wav。");
        int dpi = Number("--pdf-dpi", 300, 300, 400);
        if (dpi is not (300 or 350 or 400)) throw new Stop(2, "--pdf-dpi 只能使用 300、350 或 400。");
        var reference = d.GetValueOrDefault("--reference-counts");
        if (reference is not null && !File.Exists(reference)) throw new Stop(2, "找不到音頭對照資料。");
        var sourcePdf = d.GetValueOrDefault("--source-pdf");
        var compare = d.GetValueOrDefault("--compare-score");
        if (sourcePdf is not null && (reference is null || !File.Exists(sourcePdf) || Path.GetExtension(args[0]).Equals(".pdf", StringComparison.OrdinalIgnoreCase)))
            throw new Stop(2, "--source-pdf 只用於 MusicXML 輸入，且須搭配 --reference-counts。");
        if (compare is not null && (!File.Exists(compare) || Path.GetExtension(compare).ToLowerInvariant() is not (".xml" or ".musicxml" or ".mxl")))
            throw new Stop(2, "--compare-score 須指定第二份 MusicXML 或 MXL。");
        return new(Path.GetFullPath(args[0]), Path.GetFullPath(d.GetValueOrDefault("--out", "score2audio-output")), format,
            Number("--tempo", 88, 20, 300), Number("--timeout", 600, 1, 3600), d.GetValueOrDefault("--audiveris"), d.GetValueOrDefault("--musescore"), dpi, reference is null ? null : Path.GetFullPath(reference), strict, reviewOnly, sourcePdf is null ? null : Path.GetFullPath(sourcePdf), compare is null ? null : Path.GetFullPath(compare));
    }

    static string Locate(string? supplied, string variable, params string[] names)
    {
        var setting = supplied ?? Environment.GetEnvironmentVariable(variable);
        if (!string.IsNullOrWhiteSpace(setting))
        {
            var p = Path.GetFullPath(setting);
            if (File.Exists(p) && (!OperatingSystem.IsWindows() || Path.GetExtension(p).Equals(".exe", StringComparison.OrdinalIgnoreCase)))
                return p;
            throw new Stop(3, $"找不到可執行檔：{variable}，請指定有效路徑。");
        }
        foreach (var dir in (Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries))
        {
            if (!Path.IsPathFullyQualified(dir.Trim('"'))) continue;
            foreach (var name in names)
            {
                var p = Path.Combine(dir.Trim('"'), name + (OperatingSystem.IsWindows() ? ".exe" : ""));
                if (File.Exists(p)) return p;
            }
        }
        throw new Stop(3, $"未找到 {names[0]}。請安裝並設定 {variable}，或用選項指定路徑。");
    }

    static async Task Engine(string exe, string[] args, string job, string label, int seconds, int error, CancellationToken token)
    {
        var psi = new ProcessStartInfo(exe)
        {
            WorkingDirectory = job, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardOutput = true, RedirectStandardError = true,
        };
        foreach (var a in args) psi.ArgumentList.Add(a);
        using var process = new Process { StartInfo = psi };
        using var stdout = File.Create(Path.Combine(job, $"{label}.stdout.log"));
        using var stderr = File.Create(Path.Combine(job, $"{label}.stderr.log"));
        try { if (!process.Start()) throw new Stop(error, $"無法啟動 {label}。"); }
        catch (System.ComponentModel.Win32Exception ex) { throw new Stop(error, $"無法啟動 {label}：{ex.Message}"); }

        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(seconds));
        using var linked = CancellationTokenSource.CreateLinkedTokenSource(token, deadline.Token);
        try
        {
            await Task.WhenAll(
                process.WaitForExitAsync(linked.Token),
                process.StandardOutput.BaseStream.CopyToAsync(stdout, linked.Token),
                process.StandardError.BaseStream.CopyToAsync(stderr, linked.Token));
        }
        catch (Exception ex)
        {
            try { if (!process.HasExited) process.Kill(entireProcessTree: true); }
            catch (Exception kill) when (kill is InvalidOperationException or System.ComponentModel.Win32Exception) { }
            if (ex is OperationCanceledException)
            {
                token.ThrowIfCancellationRequested();
                throw new Stop(error, $"{label} 執行超時（{seconds} 秒）。");
            }
            throw;
        }
        if (process.ExitCode != 0) throw new Stop(error, $"{label} 失敗（退出代碼 {process.ExitCode}）。請檢查日誌。");
    }

    static (XDocument Score, int Count) ReadScore(string path)
    {
        try
        {
            using var file = File.OpenRead(path);
            if (file.Length > MaxXml) throw new Stop(4, "MusicXML 超過大小上限。");
            XDocument doc;
            XDocument Read(Stream s)
            {
                using var reader = XmlReader.Create(s, new XmlReaderSettings
                {
                    DtdProcessing = DtdProcessing.Ignore, XmlResolver = null, MaxCharactersInDocument = MaxXml
                });
                return XDocument.Load(reader);
            }
            if (Path.GetExtension(path).Equals(".mxl", StringComparison.OrdinalIgnoreCase))
            {
                using var archive = new ZipArchive(file, ZipArchiveMode.Read);
                var container = archive.GetEntry("META-INF/container.xml") ?? throw new Stop(4, "MXL 缺少曲譜索引。");
                if (container.Length > 64 * 1024) throw new Stop(4, "曲譜索引異常。");
                using var index = container.Open();
                var roots = Read(index).Descendants().Where(n => n.Name.LocalName == "rootfile")
                    .Where(n => (string?)n.Attribute("media-type") is null or "application/vnd.recordare.musicxml+xml")
                    .Select(n => (string?)n.Attribute("full-path")).Where(n => !string.IsNullOrWhiteSpace(n)).Distinct().ToArray();
                if (roots.Length != 1) throw new Stop(4, "MXL 必須包含一首 MusicXML 樂譜。");
                var entry = archive.GetEntry(roots[0]!) ?? throw new Stop(4, "找不到 MXL 內的樂譜。");
                if (entry.Length > MaxXml) throw new Stop(4, "解壓後 MusicXML 超過大小上限。");
                using var xml = entry.Open();
                doc = Read(xml);
            }
            else doc = Read(file);
            var root = doc.Root;
            if (root?.Name.LocalName != "score-partwise") throw new Stop(4, "只支援單首 score-partwise MusicXML。");
            var ns = root.Name.Namespace;
            var parts = root.Elements(ns + "part").ToArray();
            if (parts.Length != 1) throw new Stop(4, "第一版只支援單一樂器聲部的鋼琴譜（可含雙手及多聲線）。");
            var measures = parts[0].Elements(ns + "measure").ToArray();
            if (!measures.SelectMany(m => m.Elements(ns + "note")).Any(n => n.Element(ns + "pitch") is not null))
                throw new Stop(4, "樂譜沒有可播放的音符。");
            return (doc, measures.Length);
        }
        catch (Exception e) when (e is XmlException or InvalidDataException)
        { throw new Stop(4, $"MusicXML 無法解析：{e.Message}"); }
    }

    static bool ApplyTempo(XDocument score, int bpm)
    {
        var root = score.Root!;
        var ns = root.Name.Namespace;
        if (root.Descendants(ns + "sound").Any(x => double.TryParse((string?)x.Attribute("tempo"), NumberStyles.Float, CultureInfo.InvariantCulture, out var n) && n > 0) ||
            root.Descendants(ns + "metronome").Any(x => x.Element(ns + "per-minute") is not null)) return false;
        var m = root.Element(ns + "part")!.Element(ns + "measure")!;
        var dir = new XElement(ns + "direction",
            new XElement(ns + "direction-type", new XElement(ns + "metronome",
              new XElement(ns + "beat-unit", "quarter"), new XElement(ns + "per-minute", bpm))),
            new XElement(ns + "sound", new XAttribute("tempo", bpm)));
        var attr = m.Elements(ns + "attributes").FirstOrDefault();
        if (attr is null) m.AddFirst(dir); else attr.AddAfterSelf(dir);
        return true;
    }

    static void ValidateMidi(string path)
    {
        if (!File.Exists(path) || new FileInfo(path).Length<22)
            throw new Stop(4,"播放前置檢查未產出 MIDI。");
        using var f=File.OpenRead(path);
        Span<byte> h=stackalloc byte[14];
        f.ReadExactly(h);
        uint chunk=BinaryPrimitives.ReadUInt32BigEndian(h[4..8]);
        if (!h[..4].SequenceEqual("MThd"u8) || chunk<6 || (long)chunk+16>f.Length ||
            BinaryPrimitives.ReadUInt16BigEndian(h[10..12])==0 || BinaryPrimitives.ReadUInt16BigEndian(h[12..14])==0)
            throw new Stop(4,"播放前置 MIDI 檔頭不正確。");
        f.Position=8+chunk;
        f.ReadExactly(h[..8]);
        if (!h[..4].SequenceEqual("MTrk"u8) || BinaryPrimitives.ReadUInt32BigEndian(h[4..8])>f.Length-f.Position)
            throw new Stop(4,"播放前置 MIDI 第一段軌道不完整。");
    }

    static void ValidateAudio(string path, string format)
    {
        if (!File.Exists(path) || new FileInfo(path).Length < 16) throw new Stop(5, "沒有產出可用的音檔。");
        using var f = File.OpenRead(path);
        Span<byte> h = stackalloc byte[12];
        f.ReadExactly(h);
        if (format == "mp3")
        {
            // This is a container sanity check, not a decoder or loudness check.
            if (h[..3].SequenceEqual("ID3"u8))
            {
                long size = 10 + ((h[6] & 127) << 21) + ((h[7] & 127) << 14) + ((h[8] & 127) << 7) + (h[9] & 127);
                if ((h[5] & 0x10) != 0 && h[3] == 4) size += 10;
                if (size + 4 > f.Length) throw new Stop(5, "MP3 只有標籤，沒有音訊框。");
                f.Position = size;
                f.ReadExactly(h[..4]);
            }
            if (h[0] != 255 || (h[1] & 0xE0) != 0xE0 || (h[1] & 6) != 2)
                throw new Stop(5, "MP3 缺少有效的音訊框檔頭。");
            return;
        }
        if (!h[..4].SequenceEqual("RIFF"u8) || !h[8..].SequenceEqual("WAVE"u8))
            throw new Stop(5, "輸出不是 RIFF WAV。");
        int encoding = 0, bits = 0;
        byte[] buffer = new byte[65536];
        while (f.Position + 8 <= f.Length)
        {
            f.ReadExactly(h[..8]);
            long length = BinaryPrimitives.ReadUInt32LittleEndian(h[4..8]);
            long end = f.Position + length;
            if (end > f.Length) throw new Stop(5, "WAV 資料已截斷。");
            if (h[..4].SequenceEqual("fmt "u8) && length >= 16)
            {
                Span<byte> fmt = buffer.AsSpan(0, 16);
                f.ReadExactly(fmt);
                encoding = BinaryPrimitives.ReadUInt16LittleEndian(fmt);
                bits = BinaryPrimitives.ReadUInt16LittleEndian(fmt[14..16]);
            }
            else if (h[..4].SequenceEqual("data"u8) && length > 0)
            {
                bool pcm = encoding == 1 && bits is (8 or 16 or 24 or 32);
                bool ieee = encoding == 3 && bits is (32 or 64);
                if (!pcm && !ieee) throw new Stop(5, "WAV 必須是 PCM 或 IEEE float 格式。");
                int sampleBytes = bits / 8;
                if (length % sampleBytes != 0) throw new Stop(5, "WAV 樣本資料不完整。");
                byte silence = bits == 8 ? (byte)128 : (byte)0;
                bool audible = false;
                while (f.Position < end)
                {
                    int n = (int)Math.Min(buffer.Length, end - f.Position);
                    f.ReadExactly(buffer.AsSpan(0, n));
                    if (pcm && buffer.AsSpan(0, n).ContainsAnyExcept(silence)) return;
                    if (!ieee) continue;
                    for (int i = 0; i < n; i += sampleBytes)
                    {
                        var data = buffer.AsSpan(i, sampleBytes);
                        double sample = bits == 32 ? BinaryPrimitives.ReadSingleLittleEndian(data) : BinaryPrimitives.ReadDoubleLittleEndian(data);
                        if (!double.IsFinite(sample)) throw new Stop(5, "WAV 包含非有限浮點樣本。");
                        if (Math.Abs(sample) > 1e-8) audible = true;
                    }
                }
                if (audible) return;
                throw new Stop(5, "WAV 的全部取樣皆為靜音。");
            }
            f.Position = end + (length & 1);
        }
        throw new Stop(5, "WAV 沒有音訊資料。");
    }

    sealed class Stop(int code, string message) : Exception(message) { public int Code { get; } = code; }
    sealed record Options(string Input, string Root, string Format, int Tempo, int Timeout, string? Audiveris, string? MuseScore, int PdfDpi, string? ReferenceCounts, bool Strict, bool ReviewOnly, string? SourcePdf, string? CompareScore);
}
