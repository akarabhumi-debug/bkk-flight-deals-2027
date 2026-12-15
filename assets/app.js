/* ทริปไม่ต้องลางาน & หยุดยาว 2027 — Vanilla JS (loads data/deals.json) */
(() => {
  'use strict';

  const DATA_URL = 'data/deals.json';
  const $ = (s, e = document) => e.querySelector(s);
  const $$ = (s, e = document) => [...e.querySelectorAll(s)];

  const state = {
    data: null,
    country: new URLSearchParams(location.search).get('c') || 'all',
    leave: 'all',
    origin: 'all',
    type: 'all',
    sort: 'date',
    query: '',
  };

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const thb = (n) => '฿' + Math.round(n).toLocaleString('en-US');
  const TH_M = ['ม.ค.', 'ก.พ.', 'มี.ค.', 'เม.ย.', 'พ.ค.', 'มิ.ย.', 'ก.ค.', 'ส.ค.', 'ก.ย.', 'ต.ค.', 'พ.ย.', 'ธ.ค.'];
  const TH_D = ['อา.', 'จ.', 'อ.', 'พ.', 'พฤ.', 'ศ.', 'ส.'];
  const pd = (s) => { const [y, m, d] = s.split('-').map(Number); return new Date(y, m - 1, d); };
  const norm = (s) => String(s || '').toLowerCase().normalize('NFC').trim();
  const hl = (text, q) => {
    const t = esc(text);
    if (!q) return t;
    const i = norm(text).indexOf(q);
    if (i < 0) return t;
    const raw = String(text);
    return esc(raw.slice(0, i)) + '<mark>' + esc(raw.slice(i, i + q.length)) + '</mark>' + esc(raw.slice(i + q.length));
  };
  const fmtRange = (a, b) => {
    const A = pd(a), B = pd(b);
    if (A.getFullYear() !== B.getFullYear())
      return `${TH_D[A.getDay()]} ${A.getDate()} ${TH_M[A.getMonth()]} ${A.getFullYear()} – ${TH_D[B.getDay()]} ${B.getDate()} ${TH_M[B.getMonth()]} ${B.getFullYear()}`;
    return `${TH_D[A.getDay()]} ${A.getDate()} ${TH_M[A.getMonth()]} – ${TH_D[B.getDay()]} ${B.getDate()} ${TH_M[B.getMonth()]} ${B.getFullYear()}`;
  };
  const fmtUpdated = (iso) => {
    const d = new Date(iso);
    if (isNaN(d)) return iso || '-';
    return new Intl.DateTimeFormat('th-TH-u-ca-gregory', {
      day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Bangkok',
    }).format(d) + ' น.';
  };

  let toastTimer;
  function toast(msg) {
    const t = $('#toast');
    t.textContent = msg;
    t.classList.remove('opacity-0', 'translate-y-4');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.add('opacity-0', 'translate-y-4'), 2500);
  }

  async function loadData({ manual = false } = {}) {
    const btn = $('#refresh-btn'), icon = $('#refresh-icon');
    btn.disabled = true; icon.classList.add('spin');
    try {
      const res = await fetch(`${DATA_URL}?t=${Date.now()}`, { cache: 'no-store' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (!Array.isArray(data.holiday_trips)) throw new Error('รูปแบบข้อมูลไม่ถูกต้อง');
      state.data = data;
      if (state.country !== 'all' && !data.countries.some((c) => c.id === state.country)) state.country = 'all';
      renderAll();
      if (manual) toast(`อัปเดตข้อมูลแล้ว · ล่าสุด ${fmtUpdated(data.last_updated)}`);
    } catch (err) {
      console.warn('[holidays] load failed:', err);
      if (!state.data) {
        $('#holiday-list').innerHTML = `<div class="card p-6 text-center md:col-span-2 xl:col-span-3">
          <p class="font-semibold">โหลดข้อมูลไม่สำเร็จ</p>
          <p class="mt-1 text-xs text-muted">${esc(err.message)} — กรุณารันผ่านเว็บเซิร์ฟเวอร์หรือดีพลอยขึ้น Vercel</p>
        </div>`;
      } else toast('โหลดข้อมูลใหม่ไม่สำเร็จ — แสดงข้อมูลเดิม');
    } finally {
      btn.disabled = false; icon.classList.remove('spin');
    }
  }

  const routeMatches = (r, countryId = state.country) =>
    (countryId === 'all' || r.country === countryId) &&
    (state.origin === 'all' || r.origin === state.origin) &&
    (state.type === 'all' || r.airline_type === state.type);

  const holidayMatchesLeave = (h) =>
    state.leave === 'all' || (state.leave === 'zero' ? h.leave_days === 0 : h.leave_days > 0);

  function getFilteredHolidays() {
    const q = norm(state.query);
    const items = [];
    for (const h of state.data.holiday_trips) {
      if (!holidayMatchesLeave(h)) continue;
      let routes = h.routes.filter((r) => routeMatches(r));
      if (!routes.length) continue;

      if (q) {
        const hHit = [h.name, h.leave_detail, h.flight_plan, h.note, TH_M[pd(h.start).getMonth()]].some((s) => norm(s).includes(q));
        const rHits = routes.filter((r) => [r.city_th, r.city_en, r.destination, r.origin, r.airline].some((s) => norm(s).includes(q)));
        if (!hHit && !rHits.length) continue;
        if (!hHit && rHits.length) routes = rHits;
      }

      routes.sort((a, b) => a.est_price_thb - b.est_price_thb);
      // In "all countries" mode, show the cheapest matching route per country so each card stays clean & comparable
      const displayRoutes = state.country === 'all'
        ? Object.values(routes.reduce((acc, r) => (acc[r.country] ? acc : { ...acc, [r.country]: r }), {}))
            .sort((a, b) => a.est_price_thb - b.est_price_thb)
        : routes;

      items.push({ h, routes: displayRoutes, minPrice: displayRoutes[0].est_price_thb });
    }

    if (state.sort === 'price') items.sort((a, b) => a.minPrice - b.minPrice);
    else if (state.sort === 'days') items.sort((a, b) => b.h.days_off - a.h.days_off || a.h.leave_days - b.h.leave_days);
    else items.sort((a, b) => a.h.start.localeCompare(b.h.start));

    return items;
  }

  function renderHeader() {
    const { last_updated, data_note } = state.data;
    const el = $('#last-updated');
    el.textContent = fmtUpdated(last_updated);
    el.setAttribute('datetime', last_updated);
    $('#data-note').textContent = data_note ? `ⓘ ${data_note}` : '';
  }

  function renderTabs() {
    const tabs = [{ id: 'all', name_th: 'ทุกประเทศ', flag: '🌏' }, ...state.data.countries];
    $('#country-tabs').innerHTML = tabs.map((c) => {
      const prices = state.data.holiday_trips
        .filter(holidayMatchesLeave)
        .flatMap((h) => h.routes.filter((r) => routeMatches(r, c.id)).map((r) => r.est_price_thb));
      const min = prices.length ? Math.min(...prices) : null;
      return `
        <button type="button" role="tab" id="tab-${c.id}" data-country="${c.id}" aria-selected="${c.id === state.country}"
          class="country-tab min-w-[126px] shrink-0 sm:min-w-0">
          <div class="flex items-center gap-2">
            <span class="text-xl leading-none" aria-hidden="true">${c.flag}</span>
            <div class="min-w-0">
              <div class="truncate text-sm font-bold leading-tight">${esc(c.name_th)}</div>
              <div class="tab-muted text-xs text-muted">${min ? `เริ่ม <span class="tab-price num font-bold text-ink">${thb(min)}</span>` : 'ไม่มีเส้นทาง'}</div>
            </div>
          </div>
        </button>`;
    }).join('');
  }

  function renderKPIs(items) {
    const zeroCount = items.filter((x) => x.h.leave_days === 0).length;
    const cheapest = items.length ? Math.min(...items.map((x) => x.minPrice)) : null;
    $('#kpi-strip').innerHTML = `
      <div class="card px-3 py-2.5 text-center sm:min-w-[106px]">
        <div class="num text-lg font-bold text-ink">${items.length}</div>
        <div class="text-xs text-muted">ช่วงหยุดยาว</div>
      </div>
      <div class="card px-3 py-2.5 text-center sm:min-w-[106px]">
        <div class="num text-lg font-bold text-emerald-700">${zeroCount}</div>
        <div class="text-xs text-muted">ไม่ต้องลาเลย</div>
      </div>
      <div class="card px-3 py-2.5 text-center sm:min-w-[120px]">
        <div class="num text-lg font-bold text-lagoon-700">${cheapest ? thb(cheapest) : '—'}</div>
        <div class="text-xs text-muted">เริ่มถูกสุด</div>
      </div>`;
  }

  function renderHolidays() {
    const items = getFilteredHolidays();
    renderKPIs(items);
    const q = norm(state.query);
    const countryMap = Object.fromEntries(state.data.countries.map((c) => [c.id, c]));
    const now = new Date(); now.setHours(0, 0, 0, 0);
    const PEAK = {
      low: ['ราคา: ต่ำ (น่าจอง)', 'bg-emerald-50 text-emerald-800 ring-1 ring-emerald-200/70'],
      mid: ['ราคา: ปานกลาง', 'bg-amber-50 text-amber-800 ring-1 ring-amber-200/70'],
      high: ['ราคา: พีค (รีบจอง)', 'bg-rose-50 text-rose-700 ring-1 ring-rose-200/70'],
    };

    const countryLabel = state.country === 'all' ? 'ทุกประเทศ (4 ประเทศ)' : `${countryMap[state.country].flag} ${countryMap[state.country].name_th}`;
    $('#result-meta').textContent = `แสดง ${items.length} ช่วงวันหยุด · ${countryLabel}`;

    if (!items.length) {
      $('#holiday-list').innerHTML = `
        <div class="card p-8 text-center md:col-span-2 xl:col-span-3">
          <p class="text-base font-bold">ไม่พบทริปวันหยุดที่ตรงกับตัวกรอง</p>
          <p class="mt-1 text-sm text-muted">ลองเปลี่ยนสนามบินต้นทาง ประเภทสายการบิน หรือคำค้นหา</p>
          <button type="button" id="reset-filters" class="mt-4 rounded-xl bg-ink px-4 py-2 text-xs font-semibold text-white">ล้างตัวกรองทั้งหมด</button>
        </div>`;
      $('#reset-filters').addEventListener('click', resetFilters);
      return;
    }

    $('#holiday-list').innerHTML = items.map(({ h, routes }, idx) => {
      const start = pd(h.start);
      const diff = Math.round((start - now) / 86400000);
      const countdown = diff > 0 ? `อีก ${diff} วัน` : diff === 0 ? 'วันนี้!' : (pd(h.end) >= now ? 'กำลังหยุด' : 'ผ่านไปแล้ว');
      const [peakLabel, peakCls] = PEAK[h.peak_level] || PEAK.mid;

      const routeCards = routes.map((r) => {
        const flag = countryMap[r.country]?.flag || '';
        const bagLabel = r.baggage.checked_included
          ? `<span class="text-emerald-700 font-medium">โหลด ${esc(r.baggage.checked)} ✓</span>`
          : `<span class="text-muted">Carry-on ${esc(r.baggage.carry_on)}</span>`;
        const typeTag = r.airline_type === 'lowcost'
          ? '<span class="rounded bg-amber-100/80 px-1.5 py-0.5 text-xs font-semibold text-amber-800">LCC</span>'
          : '<span class="rounded bg-sky-100/80 px-1.5 py-0.5 text-xs font-semibold text-sky-800">Full</span>';
        return `
          <div class="rounded-xl border border-line/80 bg-mist/60 p-3">
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <div class="num flex flex-wrap items-center gap-1.5 text-sm font-bold">
                  <span>${flag}</span>
                  <span class="rounded bg-ink px-1.5 py-0.5 text-xs text-white">${esc(r.origin)}</span>
                  <span class="text-muted">→</span>
                  <span>${hl(r.destination, q)}</span>
                  <span class="font-semibold">${hl(r.city_th, q)}</span>
                </div>
                <div class="mt-1 flex flex-wrap items-center gap-1.5 text-xs text-muted">
                  <span>${hl(r.airline, q)}</span>
                  ${typeTag}
                  <span>·</span>
                  ${bagLabel}
                </div>
              </div>
              <div class="shrink-0 text-right">
                <div class="num text-base font-bold text-lagoon-700">≈ ${thb(r.est_price_thb)}</div>
                <div class="text-xs text-muted">ไป-กลับ</div>
              </div>
            </div>
            <div class="mt-2.5 grid grid-cols-4 gap-1.5">
              <a class="link-pill" href="${esc(r.links.google_flights)}" target="_blank" rel="noopener noreferrer">Google</a>
              <a class="link-pill" href="${esc(r.links.skyscanner)}" target="_blank" rel="noopener noreferrer">Skyscanner</a>
              <a class="link-pill" href="${esc(r.links.kayak)}" target="_blank" rel="noopener noreferrer">Kayak</a>
              <a class="link-pill" href="${esc(r.links.ota.url)}" target="_blank" rel="noopener noreferrer">${esc(r.links.ota.name)}</a>
            </div>
          </div>`;
      }).join('');

      return `
        <article class="card fade-in flex flex-col p-4 sm:p-5" style="animation-delay:${Math.min(idx, 8) * 35}ms" id="holiday-${esc(h.id)}">
          <div class="flex items-start gap-3">
            <div class="grid w-14 shrink-0 place-items-center rounded-xl bg-ink py-2 text-white">
              <span class="text-xs font-semibold opacity-80">${TH_M[start.getMonth()]}</span>
              <span class="num text-xl font-bold leading-none">${start.getDate()}</span>
            </div>
            <div class="min-w-0 flex-1">
              <h3 class="text-base font-bold leading-snug">${hl(h.name, q)}</h3>
              <p class="mt-0.5 text-xs text-muted">${fmtRange(h.start, h.end)}</p>
            </div>
            <span class="shrink-0 text-xs font-medium text-muted">${countdown}</span>
          </div>

          <div class="mt-3 flex flex-wrap gap-1.5">
            <span class="badge bg-lagoon-50 text-lagoon-700">หยุด ${h.days_off} วัน</span>
            ${h.leave_days === 0
              ? '<span class="badge bg-emerald-50 text-emerald-800 ring-1 ring-emerald-200/70">✓ ไม่ต้องลา</span>'
              : `<span class="badge bg-amber-50 text-amber-800 ring-1 ring-amber-200/70">ลาเพิ่ม ${h.leave_days} วัน</span>`}
            <span class="badge ${peakCls}">${peakLabel}</span>
          </div>

          <div class="mt-3 space-y-1 rounded-xl bg-lagoon-50/50 px-3 py-2 text-xs">
            <div class="font-semibold text-ink">🗓️ ${hl(h.leave_detail, q)} <span class="font-normal text-muted">· ${esc(h.holiday_type)}</span></div>
            <div class="text-ink/85">✈️ ${hl(h.flight_plan, q)}</div>
          </div>

          <div class="mt-3 space-y-2">${routeCards}</div>

          ${h.note ? `<p class="mt-auto pt-3 text-xs leading-relaxed text-muted">💡 ${hl(h.note, q)}</p>` : ''}
        </article>`;
    }).join('');
  }

  function renderAll() { renderHeader(); renderTabs(); renderHolidays(); }

  function setCountry(id) {
    if (id === state.country) return;
    state.country = id;
    const url = new URL(location.href);
    if (id === 'all') url.searchParams.delete('c'); else url.searchParams.set('c', id);
    history.replaceState(null, '', url);
    renderTabs(); renderHolidays();
  }

  function resetFilters() {
    state.country = 'all'; state.leave = 'all'; state.origin = 'all'; state.type = 'all'; state.query = ''; state.sort = 'date';
    $('#search-input').value = '';
    $('#sort-select').value = 'date';
    ['#leave-filter', '#origin-filter', '#type-filter'].forEach((sel) => {
      $$('button', $(sel)).forEach((b) => b.setAttribute('aria-checked', String(b.dataset.value === 'all')));
    });
    renderAll();
  }

  function bindSeg(sel, key) {
    const root = $(sel);
    root.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-value]');
      if (!btn) return;
      state[key] = btn.dataset.value;
      $$('button', root).forEach((b) => b.setAttribute('aria-checked', String(b === btn)));
      if (state.data) { renderTabs(); renderHolidays(); }
    });
  }

  function init() {
    $('#country-tabs').addEventListener('click', (e) => {
      const t = e.target.closest('[data-country]');
      if (t) setCountry(t.dataset.country);
    });
    bindSeg('#leave-filter', 'leave');
    bindSeg('#origin-filter', 'origin');
    bindSeg('#type-filter', 'type');
    $('#sort-select').addEventListener('change', (e) => {
      state.sort = e.target.value;
      if (state.data) renderHolidays();
    });

    let t;
    $('#search-input').addEventListener('input', (e) => {
      clearTimeout(t);
      t = setTimeout(() => { state.query = e.target.value; if (state.data) renderHolidays(); }, 150);
    });

    $('#refresh-btn').addEventListener('click', () => loadData({ manual: true }));
    loadData();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
