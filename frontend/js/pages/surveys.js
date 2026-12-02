/* 冷链跨段 · 交班贯验（coldspan-08：本页同时读 survey_svc 事件灯） */
(function () {
  async function loadEventLights() {
    const out = document.getElementById("survey-lights-out");
    if (!out) return;
    try {
      const data = await CS.api("GET", "/api/surveys/event-lights");
      const lights = data.lights || [];
      if (!lights.length) {
        out.textContent = "暂无超温事件灯。";
        return;
      }
      out.textContent = lights
        .map((l) => {
          const sigs = (l.bypass_signatures || []).join(",") || "无旁路指纹";
          const match = l.signature_matched ? "指纹已对上" : "指纹未命中";
          return [
            `箱号 ${l.box_code}`,
            `  事件档状态：${l.status || "—"} → 事件灯：${l.lamp}（${l.tone}）`,
            `  峰值 ${l.peak_c ?? "—"}℃ / 门槛 ${l.threshold_c ?? "—"}℃ · 门槛键 ${l.gate_key || "—"}`,
            `  峰值签 ${l.peak_signature || "—"} · 旁路指纹集[${sigs}] · ${match}`,
            `  判定：${l.reason || ""}`,
          ].join("\n");
        })
        .join("\n\n");
    } catch (e) {
      out.textContent = `事件灯读取失败：${e.message || e}`;
    }
  }

  CS.bindPage({
    active: "surveys",
    apiBase: "/api/surveys",
    preferredKeys: ["id", "survey_no", "box_code", "kit_light", "status", "concluded_at"],
    formMap: {

    },
  });

  loadEventLights();
  document.getElementById("btn-refresh")?.addEventListener("click", () => loadEventLights());
})();
