// Exercises the actual Studio rendering functions with a minimal DOM contract.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const src = fs.readFileSync(process.argv[2], "utf8");
function elt(tag) {
  return { tag, children: [], classList: { add() {}, remove() {} },
    appendChild(e) { this.children.push(e); }, replaceChildren() { this.children = []; },
    addEventListener() {} };
}
const box = elt("div");
const document = { createElement: elt, getElementById: () => box };
function loadFunction(name, next) {
  const start = src.indexOf("function " + name + "(");
  const end = src.indexOf(next, start);
  assert(start >= 0 && end > start, name);
  return eval("(" + src.slice(start, end).trim() + ")");
}
const el = loadFunction("el", "  function showToast");
const evidence = loadFunction("renderPlaybackEvidence", "  function renderWatchStatus");
const a2 = loadFunction("renderA2Comparison", "  async function selectJob");
const flat = e => [e, ...e.children.flatMap(flat)];
function runEvidence(report) {
  evidence(box, report);
  return flat(box);
}
const base = {status:"preview_ready", exit_code:0, audio_path:"performance.mp3",
  evidence_level:"preview_ready", midi_check:null, midi_path:null};
let nodes = runEvidence({...base, midi_error:"export failed"});
assert(nodes.some(n => n.className === "badge warning" && n.textContent.includes("僅試聽")));
assert(nodes.some(n => n.textContent?.includes("MIDI 證據不可用：export failed")));
assert(!nodes.some(n => n.className === "badge ok"));
nodes = runEvidence({...base, status:"playback_mismatch", exit_code:4, error:"oracle failed",
  midi_check:{failures:[{kind:"midi.pitch", detail:"pitch mismatch"}]}, midi_path:"performance.mid"});
assert(nodes.some(n=>n.className==="badge blocker"));
assert(nodes.some(n=>n.textContent==="oracle failed"));
assert(nodes.some(n=>n.textContent?.includes("pitch mismatch")));
nodes=runEvidence({...base, status:"verified_oracle", evidence_level:"human_verified",
  midi_path:"performance.mid", midi_check:{failures:[]}});
assert(nodes.some(n=>n.className==="badge ok" && n.textContent.includes("獨立 MIDI")));
nodes=runEvidence({...base, evidence_level:"structure_verified",
  midi_path:"performance.mid", midi_check:{failures:[]}});
assert(nodes.some(n=>n.className==="badge warning" && n.textContent.includes("非獨立驗收")));
nodes=runEvidence({...base, status:"verified_oracle", evidence_level:"verified_oracle"});
assert(!nodes.some(n=>n.className==="badge ok"));
function runA2(comparison) {
  a2({verification:{audio_comparison:comparison, suspect_measures_from_audio:[]}});
  return flat(box);
}
const common = {status:"compared_not_certified",aligned_chroma_similarity:0.999,
  aligned_pitch_energy_similarity:0.998,timing_offset_abs_p95_sec:4.2,
  alignment_coverage:{reference:{supported_active_fraction:0.8},
    candidate:{supported_active_fraction:0.6},
    matched_only_metrics:{chroma_similarity:0.88,pitch_energy_similarity:0.77}}};
nodes=runA2({...common, alignment_review_required:true,
  similarity_scope:"matched_sections_only",whole_track_similarity:null});
assert(nodes.some(n=>n.textContent?.includes("全曲相似度不可評估")));
assert(nodes.some(n=>n.textContent?.includes("僅匹配片段")));
assert(nodes.some(n=>n.textContent==="88.0%"));
assert(nodes.some(n=>n.textContent==="77.0%"));
assert(nodes.some(n=>n.textContent==="80.0%"));
assert(nodes.some(n=>n.textContent==="60.0%"));
assert(!nodes.some(n=>n.textContent==="99.9%" || n.textContent==="99.8%"));
nodes=runA2({...common,alignment_review_required:false,
  similarity_scope:"whole_track_diagnostic",
  whole_track_similarity:{chroma_similarity:0.93,pitch_energy_similarity:0.91}});
assert(nodes.some(n=>n.textContent==="93.0%"));
assert(nodes.some(n=>n.textContent==="91.0%"));
assert(nodes.some(n=>n.textContent?.includes("並非逐音正確率")));
nodes=runA2({...common,alignment_review_required:false});
assert(nodes.some(n=>n.textContent?.includes("全曲相似度不可評估")));
assert(!nodes.some(n=>n.textContent==="99.9%" || n.textContent==="99.8%"));
console.log("Studio evidence: 8 DOM cases passed");
