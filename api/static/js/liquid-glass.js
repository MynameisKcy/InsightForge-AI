/* liquid-glass.js — Liquid Glass 光学渲染器（前端增强，无后端依赖）
 * ---------------------------------------------------------------------------
 * 设计来源：液态玻璃风格参考。Chromium 支持 `backdrop-filter: url(#filter)` 时，
 * 为导航 / 按钮 / 搜索 / 浮层生成真实的 SVG 位移折射滤镜：
 *
 *   1. 解析圆角矩形（胶囊/圆角卡片）的 SDF 与解析法线；
 *   2. 仅在 8–24px 的曲面边带内产生位移，中心保持平坦（中性 128,128,128）；
 *   3. 位移量按控件尺寸限制（4–14px），方向指向控件内部，避免采样越界；
 *   4. 三通道使用略微不同的 scale 产生极轻色散（约 ±3%）；
 *   5. 通过 feImage + feDisplacementMap + feComposite 组合成滤镜；
 *   6. 指针移动时更新 --lg-mx / --lg-my，驱动细边高光；
 *   7. 按压约 110ms 压缩至 0.96，拖动时轻微横向伸展，释放后 420ms 弹性归位。
 *
 * Safari / Firefox 不支持把 SVG 滤镜用于 backdrop，检测失败时明确降级为
 * CSS 中的磨砂玻璃表面 + 1px 定向高光（不输出 url() 滤镜）。
 * 同时尊重 prefers-reduced-motion 与 prefers-reduced-transparency（由 CSS 处理）。
 * ------------------------------------------------------------------------- */
(function () {
  'use strict';

  var SVG_NS = 'http://www.w3.org/2000/svg';

  /* 需要玻璃材质（折射 + 指针高光）的元素 */
  var GLASS_SELECTOR = [
    '.nav-bar',
    '.nav-btn-login',
    '.nav-btn-github',
    '.theme-toggle',
    '.btn-secondary',
    '.btn-ghost',
    '.auth-card',
    '.input-row',
    '.scroll-bottom-btn',
    '.hamburger',
    '.theme-cycle',
    '.btn-settings',
    '.btn-logout',
    '.modal-card',
    '.toast',
    '.msg-action-btn',
    '.copy-btn',
    '.export-btn',
    '.edit-cancel'
  ].join(',');

  /* 需要按压回弹反馈的交互元素 */
  var PRESS_SELECTOR = [
    'button',
    '.btn',
    '.nav-btn',
    '.theme-toggle',
    '.msg-action-btn',
    '.copy-btn',
    '.export-btn',
    '.edit-send',
    '.edit-cancel',
    '.s-act',
    '.kb-btn',
    '.ds-btn',
    '.set-toggle',
    '.modal-btn',
    '.kb-del',
    '.ds-del',
    '.btn-new-session',
    '.theme-cycle',
    '.btn-settings',
    '.btn-logout'
  ].join(',');

  var refractSupported = false;
  var defsSvg = null;
  var filterSeq = 0;
  var filterCache = {};          /* 尺寸+圆角 key → filter id */
  var resizeObserver = null;
  var observed = typeof WeakSet === 'function' ? new WeakSet() : null;
  var refreshQueued = typeof WeakSet === 'function' ? new WeakSet() : null;

  /* ── SVG defs container ─────────────────────────────────────────────── */
  function ensureSvg() {
    if (defsSvg && defsSvg.parentNode) return defsSvg;
    defsSvg = document.createElementNS(SVG_NS, 'svg');
    defsSvg.setAttribute('id', 'lg-defs');
    defsSvg.setAttribute('aria-hidden', 'true');
    defsSvg.setAttribute('focusable', 'false');
    defsSvg.style.cssText =
      'position:fixed;left:-9999px;top:-9999px;width:0;height:0;overflow:hidden;pointer-events:none;';
    (document.body || document.documentElement).appendChild(defsSvg);
    return defsSvg;
  }

  /* ── Feature detection ──────────────────────────────────────────────── */
  function probeRefractionSupport() {
    try {
      var ua = navigator.userAgent || '';
      /* 仅 Chromium 系（Chrome / Edge / Opera / 安卓 Chrome）支持 SVG 滤镜 backdrop */
      if (/Firefox\//.test(ua) || /CriOS\//.test(ua)) return false;
      if (!/(Chrome|Chromium|Edg|OPR)\//.test(ua)) return false;
      if (!document.body) return false;

      var svg = ensureSvg();
      var filter = document.createElementNS(SVG_NS, 'filter');
      filter.setAttribute('id', 'lg-probe-filter');
      filter.setAttribute('x', '0%');
      filter.setAttribute('y', '0%');
      filter.setAttribute('width', '100%');
      filter.setAttribute('height', '100%');
      var feImage = document.createElementNS(SVG_NS, 'feImage');
      feImage.setAttribute('href', 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7');
      feImage.setAttribute('result', 'lgprobe');
      var disp = document.createElementNS(SVG_NS, 'feDisplacementMap');
      disp.setAttribute('in', 'SourceGraphic');
      disp.setAttribute('in2', 'lgprobe');
      disp.setAttribute('scale', '0');
      disp.setAttribute('xChannelSelector', 'R');
      disp.setAttribute('yChannelSelector', 'G');
      filter.appendChild(feImage);
      filter.appendChild(disp);
      svg.appendChild(filter);

      var probe = document.createElement('div');
      probe.style.cssText =
        'position:fixed;top:-10px;left:-10px;width:10px;height:10px;opacity:0;pointer-events:none;' +
        '-webkit-backdrop-filter:url(#lg-probe-filter);backdrop-filter:url(#lg-probe-filter);';
      document.body.appendChild(probe);
      var cs = window.getComputedStyle(probe);
      var val = cs.backdropFilter || cs.webkitBackdropFilter ||
                cs.getPropertyValue('backdrop-filter') || '';
      probe.parentNode.removeChild(probe);
      svg.removeChild(filter);
      return /url\(/i.test(val);
    } catch (e) {
      return false;
    }
  }

  /* ── Optics: Snell-style rounded-rect displacement map ──────────────── */
  /* 返回 { dataUrl, maxDisp }。像素在 CSS px 空间计算，映射图按尺寸上限等比缩小。 */
  function buildDisplacementMap(w, h, radius, band) {
    var maxPixels = 240000;
    var scale = Math.min(1, Math.sqrt(maxPixels / Math.max(1, w * h)));
    var mw = Math.max(1, Math.round(w * scale));
    var mh = Math.max(1, Math.round(h * scale));

    var canvas = document.createElement('canvas');
    canvas.width = mw;
    canvas.height = mh;
    var ctx = canvas.getContext('2d');
    if (!ctx) return null;
    var img = ctx.createImageData(mw, mh);
    var data = img.data;

    var hx = w / 2;
    var hy = h / 2;
    var r = Math.max(0, Math.min(radius, Math.min(hx, hy)));
    /* 按控件尺寸限制最大位移：小控件 4px，大控件至多 14px */
    var maxDisp = Math.min(14, Math.max(4, Math.min(w, h) * 0.11));

    for (var j = 0; j < mh; j++) {
      var py = (j + 0.5) / scale;
      var ay = Math.abs(py - hy);
      for (var i = 0; i < mw; i++) {
        var px = (i + 0.5) / scale;
        var ax = Math.abs(px - hx);
        var qx = ax - (hx - r);
        var qy = ay - (hy - r);
        var ux = qx > 0 ? qx : 0;
        var uy = qy > 0 ? qy : 0;
        var cornerLen = Math.sqrt(ux * ux + uy * uy);
        var insideMax = qx > qy ? qx : qy;
        var sdf = Math.min(insideMax, 0) + cornerLen - r;  /* 负值在内部 */
        var d = -sdf;
        var idx = (j * mw + i) * 4;

        if (d <= 0 || d >= band) {
          /* 平坦中心 / 外部：中性位移 */
          data[idx] = 128;
          data[idx + 1] = 128;
          data[idx + 2] = 128;
          data[idx + 3] = 255;
          continue;
        }

        /* 解析外法线（圆角区域按圆弧法线，直边按轴向） */
        var nx;
        var ny;
        if (qx > 0 && qy > 0) {
          var len = Math.sqrt(qx * qx + qy * qy) || 1;
          nx = (px >= hx ? qx : -qx) / len;
          ny = (py >= hy ? qy : -qy) / len;
        } else if (qx > qy) {
          nx = px >= hx ? 1 : -1;
          ny = 0;
        } else {
          nx = 0;
          ny = py >= hy ? 1 : -1;
        }

        /* 透镜曲面轮廓：内缘斜率 0，外缘最大（smoothstep） */
        var t = 1 - d / band;
        var f = t * t * (3 - 2 * t);

        /* 指向控件内部采样，保证背景在边缘产生可见弯折且不越界 */
        var ox = -nx * f;
        var oy = -ny * f;

        data[idx] = Math.round(127.5 + 127.5 * ox);
        data[idx + 1] = Math.round(127.5 + 127.5 * oy);
        data[idx + 2] = 128;
        data[idx + 3] = 255;
      }
    }

    ctx.putImageData(img, 0, 0);
    var dataUrl;
    try {
      dataUrl = canvas.toDataURL('image/png');
    } catch (e) {
      return null;
    }
    return { dataUrl: dataUrl, maxDisp: maxDisp };
  }

  function createFilter(id, mapDataUrl, w, h, maxDisp) {
    var svg = ensureSvg();
    var filter = document.createElementNS(SVG_NS, 'filter');
    filter.setAttribute('id', id);
    filter.setAttribute('x', '0%');
    filter.setAttribute('y', '0%');
    filter.setAttribute('width', '100%');
    filter.setAttribute('height', '100%');
    filter.setAttribute('filterUnits', 'objectBoundingBox');
    filter.setAttribute('primitiveUnits', 'userSpaceOnUse');
    filter.setAttribute('color-interpolation-filters', 'sRGB');

    var feImage = document.createElementNS(SVG_NS, 'feImage');
    feImage.setAttribute('href', mapDataUrl);
    feImage.setAttribute('x', '0');
    feImage.setAttribute('y', '0');
    feImage.setAttribute('width', String(w));
    feImage.setAttribute('height', String(h));
    feImage.setAttribute('preserveAspectRatio', 'none');
    feImage.setAttribute('result', 'lgmap');
    filter.appendChild(feImage);

    /* 位移 map 的通道偏差为 ±0.5 → offset = scale * 0.5 * u；scale = 2*maxDisp */
    var baseScale = maxDisp * 2;
    var channels = [
      { name: 'lgR0', out: 'lgR', matrix: '1 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 0 0 1 0', scale: baseScale * 1.03 },
      { name: 'lgG0', out: 'lgG', matrix: '0 0 0 0 0  0 1 0 0 0  0 0 0 0 0  0 0 0 1 0', scale: baseScale },
      { name: 'lgB0', out: 'lgB', matrix: '0 0 0 0 0  0 0 0 0 0  0 0 1 0 0  0 0 0 1 0', scale: baseScale * 0.97 }
    ];
    channels.forEach(function (ch) {
      var cm = document.createElementNS(SVG_NS, 'feColorMatrix');
      cm.setAttribute('in', 'SourceGraphic');
      cm.setAttribute('type', 'matrix');
      cm.setAttribute('values', ch.matrix);
      cm.setAttribute('result', ch.name);
      filter.appendChild(cm);

      var dm = document.createElementNS(SVG_NS, 'feDisplacementMap');
      dm.setAttribute('in', ch.name);
      dm.setAttribute('in2', 'lgmap');
      dm.setAttribute('scale', ch.scale.toFixed(3));
      dm.setAttribute('xChannelSelector', 'R');
      dm.setAttribute('yChannelSelector', 'G');
      dm.setAttribute('result', ch.out);
      filter.appendChild(dm);
    });

    var rg = document.createElementNS(SVG_NS, 'feComposite');
    rg.setAttribute('in', 'lgR');
    rg.setAttribute('in2', 'lgG');
    rg.setAttribute('operator', 'arithmetic');
    rg.setAttribute('k1', '0');
    rg.setAttribute('k2', '1');
    rg.setAttribute('k3', '1');
    rg.setAttribute('k4', '0');
    rg.setAttribute('result', 'lgRG');
    filter.appendChild(rg);

    var rgb = document.createElementNS(SVG_NS, 'feComposite');
    rgb.setAttribute('in', 'lgRG');
    rgb.setAttribute('in2', 'lgB');
    rgb.setAttribute('operator', 'arithmetic');
    rgb.setAttribute('k1', '0');
    rgb.setAttribute('k2', '1');
    rgb.setAttribute('k3', '1');
    rgb.setAttribute('k4', '0');
    filter.appendChild(rgb);

    svg.appendChild(filter);
  }

  function getFilterFor(w, h, radius, band) {
    var key = [w, h, Math.round(radius), Math.round(band)].join('x');
    if (filterCache[key]) return filterCache[key];
    var map = buildDisplacementMap(w, h, radius, band);
    if (!map) return null;
    var id = 'lg-f-' + (++filterSeq);
    createFilter(id, map.dataUrl, w, h, map.maxDisp);
    filterCache[key] = id;
    return id;
  }

  /* ── Element enhancement ────────────────────────────────────────────── */
  function getGeometry(el) {
    var w = el.offsetWidth;
    var h = el.offsetHeight;
    if (!w || !h) return null;
    var cs = window.getComputedStyle(el);
    var radius = parseFloat(cs.borderTopLeftRadius) || 0;
    if (cs.borderTopLeftRadius && cs.borderTopLeftRadius.indexOf('%') >= 0) {
      radius = (Math.min(w, h) * radius) / 100;
    }
    radius = Math.min(radius, Math.min(w, h) / 2);
    /* 折射集中在 8–24px 曲面边带 */
    var band = Math.min(24, Math.max(8, Math.min(w, h) * 0.22));
    var blurRaw = (cs.getPropertyValue('--lg-blur') || '').trim();
    var blur = /^[\d.]+(px|rem|em)$/.test(blurRaw) ? blurRaw : '14px';
    return { w: w, h: h, radius: radius, band: band, blur: blur };
  }

  function applyRefract(el) {
    if (!refractSupported) return;
    var g = getGeometry(el);
    if (!g) return;
    var key = [g.w, g.h, Math.round(g.radius), Math.round(g.band)].join('x');
    if (el.dataset.lgRefractKey === key && el.classList.contains('lg-glass')) return;
    var id = getFilterFor(g.w, g.h, g.radius, g.band);
    if (!id) return;
    el.style.setProperty(
      '--lg-refract-filter',
      'url(#' + id + ') blur(' + g.blur + ') saturate(1.12)'
    );
    el.classList.add('lg-glass');
    el.dataset.lgRefractKey = key;
  }

  function observeResize(el) {
    if (!resizeObserver || !observed || observed.has(el)) return;
    observed.add(el);
    resizeObserver.observe(el);
  }

  function scheduleRefresh(el) {
    if (!refreshQueued || refreshQueued.has(el)) return;
    refreshQueued.add(el);
    window.requestAnimationFrame(function () {
      refreshQueued.delete(el);
      applyRefract(el);
    });
  }

  function attachGlint(el) {
    if (el.__lgGlint) return;
    el.__lgGlint = true;
    el.addEventListener('pointermove', function (e) {
      var r = el.getBoundingClientRect();
      if (!r.width || !r.height) return;
      var x = ((e.clientX - r.left) / r.width) * 100;
      var y = ((e.clientY - r.top) / r.height) * 100;
      el.style.setProperty('--lg-mx', Math.max(0, Math.min(100, x)).toFixed(1) + '%');
      el.style.setProperty('--lg-my', Math.max(0, Math.min(100, y)).toFixed(1) + '%');
    }, { passive: true });
    el.addEventListener('pointerleave', function () {
      el.style.removeProperty('--lg-mx');
      el.style.removeProperty('--lg-my');
    }, { passive: true });
  }

  function enhance(el) {
    if (!el || el.nodeType !== 1) return;
    attachGlint(el);
    observeResize(el);
    applyRefract(el);
  }

  function scan(root) {
    if (!root || root.nodeType !== 1) return;
    if (root.matches && root.matches(GLASS_SELECTOR)) enhance(root);
    if (!root.querySelectorAll) return;
    var nodes = root.querySelectorAll(GLASS_SELECTOR);
    for (var i = 0; i < nodes.length; i++) enhance(nodes[i]);
  }

  /* ── Press / drag / spring interaction (delegated) ──────────────────── */
  var pressEl = null;
  var pressStartX = 0;
  var pressPointerId = null;

  function endPress() {
    if (!pressEl) return;
    pressEl.classList.remove('lg-pressing', 'lg-press-stretch');
    pressEl = null;
    pressPointerId = null;
  }

  function initPress() {
    document.addEventListener('pointerdown', function (e) {
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      var t = e.target && e.target.closest ? e.target.closest(PRESS_SELECTOR) : null;
      if (!t || t.disabled) return;
      pressEl = t;
      pressStartX = e.clientX;
      pressPointerId = e.pointerId;
      t.classList.add('lg-pressable', 'lg-pressing');
      t.classList.remove('lg-press-stretch');
    }, { passive: true });

    document.addEventListener('pointermove', function (e) {
      if (!pressEl || e.pointerId !== pressPointerId) return;
      if (Math.abs(e.clientX - pressStartX) > 6) {
        pressEl.classList.add('lg-press-stretch');
      }
    }, { passive: true });

    document.addEventListener('pointerup', endPress, { passive: true });
    document.addEventListener('pointercancel', endPress, { passive: true });
    window.addEventListener('blur', endPress);
  }

  /* ── Boot ───────────────────────────────────────────────────────────── */
  function boot() {
    refractSupported = probeRefractionSupport();
    if (refractSupported) {
      document.documentElement.classList.add('lg-refract');
    }

    if (typeof ResizeObserver === 'function') {
      resizeObserver = new ResizeObserver(function (entries) {
        for (var i = 0; i < entries.length; i++) {
          scheduleRefresh(entries[i].target);
        }
      });
    }

    scan(document.body);
    initPress();

    /* 动态节点（toast / 消息操作 / 导出按钮 / 弹窗内容） */
    if (typeof MutationObserver === 'function') {
      var mo = new MutationObserver(function (mutations) {
        for (var m = 0; m < mutations.length; m++) {
          var added = mutations[m].addedNodes;
          for (var n = 0; n < added.length; n++) {
            var node = added[n];
            if (node.nodeType !== 1) continue;
            if (node.id === 'lg-defs' || node === defsSvg) continue;
            scan(node);
          }
        }
      });
      mo.observe(document.body, { childList: true, subtree: true });
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
