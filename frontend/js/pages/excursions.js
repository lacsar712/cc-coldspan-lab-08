/* 冷链跨段 · 超温事件（coldspan-08 峰门槛关闭写口前端） */
(function () {
  const BOX_HINT = "例如 BOX-巴苗托11";

  function renderDetail(detail) {
    const out = document.getElementById("exc-detail-out");
    if (!out || !detail) return;
    const it = detail.item || {};
    const g = detail.gate || {};
    const lamp = detail.lamp || {};
    const shadows = detail.shadows || [];
    const lines = [
      `事件 #${it.id} · 箱号 ${it.box_code || ""}`,
      `峰值 ${g.peak_c ?? it.peak_c}℃ / 门槛 ${g.threshold_c ?? it.threshold_c}℃`,
      `门槛判定：${g.allowed ? "已达门槛，允许关闭" : "未达门槛，禁止关闭"}`,
      `事件灯：${lamp.lamp || it.status}（${lamp.tone || ""}）`,
      `门槛键：${g.gate_key || ""}`,
      `峰值签：${g.signature || ""}`,
      `快照状态：${(detail.snapshot || {}).refresh_state || "无快照"}`,
      `旁路影子：${shadows.length} 条`,
    ];
    shadows.forEach((s, i) => {
      lines.push(
        `  影子${i + 1}：${s.shift_tag || s.actor} · ${s.action} · ${s.peak_signature} · ${s.reject_reason}`,
      );
    });
    out.textContent = lines.join("\n");
  }

  async function loadDetail(id) {
    const out = document.getElementById("exc-detail-out");
    if (out) out.textContent = "正在读取事件详情与门槛…";
    try {
      const data = await CS.api("GET", `/api/excursions/${id}/detail`);
      renderDetail(data.detail);
    } catch (e) {
      if (out) out.textContent = `详情读取失败：${e.message || e}`;
      CS.flash(String(e.message || e), true);
    }
  }

  async function loadSplit() {
    const out = document.getElementById("exc-split-out");
    if (!out) return;
    try {
      const data = await CS.api("GET", "/api/excursions/read-set");
      const fmt = (rows) =>
        rows.map((r) => `  #${r.id} ${r.box_code} 峰值${r.peak_c}/门槛${r.threshold_c} → ${r.event_light}`).join("\n") || "  （无）";
      out.textContent =
        `已核验关闭 closed_verified（${data.closed_verified.length}）：\n${fmt(data.closed_verified)}\n\n` +
        `假关 false_closed（${data.false_closed.length}，已退出已关列表）：\n${fmt(data.false_closed)}\n\n` +
        `仍未关 open_gated（${data.open_gated.length}）：\n${fmt(data.open_gated)}\n`;
    } catch (e) {
      out.textContent = `拆边读集合读取失败：${e.message || e}`;
    }
  }

  CS.bindPage({
    active: "excursions",
    apiBase: "/api/excursions",
    preferredKeys: ["id", "box_code", "peak_c", "threshold_c", "status", "opened_at"],
    // 状态列改读 survey/event_lamp 同源的派生事件灯：低峰/假关不再假绿。
    statusKey: "event_light",
    rowActions: (row) =>
      `<button type="button" class="btn-sm" data-cs-detail="${row.id}">详情对门槛</button> ` +
      `<button type="button" class="btn-sm btn-close-event" data-cs-close="${row.id}" data-write-only>关闭事件</button>`,
    formMap: {
      peak_c: (v) => Number(v),
      threshold_c: (v) => Number(v),
    },
  });

  loadSplit();
  document.getElementById("btn-refresh")?.addEventListener("click", () => loadSplit());

  // 事件席四下之「尝试关闭 / 打开详情对门槛」：委托绑定，表格重渲染后仍有效。
  const host = document.getElementById("data-table");
  if (host) {
    host.addEventListener("click", async (ev) => {
      const closeBtn = ev.target.closest("[data-cs-close]");
      const detailBtn = ev.target.closest("[data-cs-detail]");
      if (detailBtn) {
        await loadDetail(detailBtn.getAttribute("data-cs-detail"));
        return;
      }
      if (!closeBtn) return;
      if (!CS.canWrite()) {
        CS.flash("观察员只读，不能关闭超温事件", true);
        return;
      }
      const id = closeBtn.getAttribute("data-cs-close");
      const shiftEl = document.getElementById("cs-shift");
      const shiftTag = (shiftEl && shiftEl.value || "").trim();
      closeBtn.disabled = true;
      try {
        const data = await CS.api("POST", `/api/excursions/${id}/close`, {
          shift_tag: shiftTag || null,
        });
        CS.flash(`关闭成功：${(data.gate && data.gate.reason) || "峰值已达门槛，事件已关闭"}`);
        if (typeof CS._pageReload === "function") await CS._pageReload();
        await loadDetail(id);
        loadSplit();
      } catch (e) {
        // 拒因直接进 flash（事件列表读拒因），并刷新派生灯，假关不会退出异常链路。
        CS.flash(`关闭被拒：${e.message || e}`, true);
        if (typeof CS._pageReload === "function") await CS._pageReload();
        await loadDetail(id);
        loadSplit();
      } finally {
        closeBtn.disabled = false;
      }
    });
  }

  // 跨表联检框占位提示对齐巴苗托11 场景。
  const crossBox = document.getElementById("cross-box");
  if (crossBox && !crossBox.getAttribute("placeholder")) {
    crossBox.setAttribute("placeholder", BOX_HINT);
  }
})();
