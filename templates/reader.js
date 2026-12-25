(function () {
  "use strict";

  var body = document.body;
  var root = body.getAttribute("data-root") || "";
  var searchVer = body.getAttribute("data-search-ver") || "";
  var STATE_KEY = "rssReaderStateV1";
  var PAGE_SIZE = 20;

  var digestItems = document.getElementById("digest-items");
  var readerResults = document.getElementById("reader-results");
  var searchForm = document.getElementById("reader-search");
  var searchInput = document.getElementById("reader-q");
  var clearBtn = document.getElementById("reader-clear");
  var includeInput = document.getElementById("kw-include");
  var excludeInput = document.getElementById("kw-exclude");
  var statusEl = document.getElementById("reader-tools-status");
  var headingEl = document.getElementById("page-heading");
  var subEl = document.getElementById("page-sub");

  var origHeading = headingEl ? headingEl.textContent : "";
  var origSub = subEl ? subEl.textContent : "";
  var pageItems = Array.prototype.slice.call(document.querySelectorAll("#digest-items .item"));

  var currentFilter = "all";
  var currentCategory = "";
  var currentMode = "page"; // page | search | saved
  var query = "";
  var kwInclude = "";
  var kwExclude = "";
  var currentPage = 1;
  var currentResults = [];
  var currentEmptyText = "";
  var allSearchItems = null;
  var indexPromise = null;
  var state = loadState();

  function $(id) { return document.getElementById(id); }

  function emptyState() {
    return { read: {}, fav: {}, later: {}, meta: {} };
  }

  function loadState() {
    try {
      var raw = JSON.parse(localStorage.getItem(STATE_KEY) || "{}");
      var s = emptyState();
      if (raw && typeof raw === "object") {
        ["read", "fav", "later", "meta"].forEach(function (k) {
          if (raw[k] && typeof raw[k] === "object" && !Array.isArray(raw[k])) s[k] = raw[k];
        });
      }
      return s;
    } catch (e) {
      return emptyState();
    }
  }

  function saveState() {
    try { localStorage.setItem(STATE_KEY, JSON.stringify(state)); } catch (e) {}
  }

  function setStatus(text) {
    if (statusEl) statusEl.textContent = text || "";
  }

  function setHeading(title, sub) {
    if (headingEl) headingEl.textContent = title || "";
    if (subEl) subEl.textContent = sub || "";
  }

  function parseTerms(text) {
    return String(text || "").toLowerCase().split(/[\s,，、;；]+/).filter(Boolean);
  }

  function escapeRegExp(s) {
    return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function highlightInto(el, text, terms) {
    if (!el) return;
    var value = String(text || "");
    el.textContent = "";
    if (!value) return;
    if (!terms || !terms.length) {
      el.textContent = value;
      return;
    }
    var unique = [];
    terms.forEach(function (t) { if (t && unique.indexOf(t) === -1) unique.push(t); });
    unique.sort(function (a, b) { return b.length - a.length; });
    if (!unique.length) { el.textContent = value; return; }
    var re = new RegExp(unique.map(escapeRegExp).join("|"), "gi");
    var last = 0;
    var m;
    while ((m = re.exec(value))) {
      if (m[0] === "") { re.lastIndex++; continue; }
      if (m.index > last) el.appendChild(document.createTextNode(value.slice(last, m.index)));
      var mark = document.createElement("mark");
      mark.textContent = m[0];
      el.appendChild(mark);
      last = m.index + m[0].length;
    }
    if (last < value.length) el.appendChild(document.createTextNode(value.slice(last)));
  }

  function activeHighlightTerms() {
    var terms = parseTerms(query).concat(parseTerms(kwInclude));
    var out = [];
    terms.forEach(function (t) { if (out.indexOf(t) === -1) out.push(t); });
    return out;
  }

  function metaFromEl(el) {
    return {
      url: el.getAttribute("data-url") || "",
      title: el.getAttribute("data-title") || "",
      summary: el.getAttribute("data-summary") || "",
      source: el.getAttribute("data-source") || "",
      category: el.getAttribute("data-category") || "",
      date: el.getAttribute("data-date") || "",
      published: parseInt(el.getAttribute("data-published") || "0", 10) || 0,
      also: (el.getAttribute("data-also") || "").split("、").filter(Boolean)
    };
  }

  function metaFromIndex(x) {
    return {
      url: x.u || "",
      title: x.t || "",
      summary: x.s || "",
      source: x.src || "",
      category: x.c || "",
      date: x.d || "",
      published: Number(x.ts) || 0,
      also: Array.isArray(x.a) ? x.a.filter(Boolean) : []
    };
  }

  function itemMatches(item, qTerms, incTerms, excTerms) {
    var hay = [
      item.title || "",
      item.summary || "",
      item.source || "",
      item.category || "",
      (item.also || []).join(" ")
    ].join(" ").toLowerCase();
    var i;
    for (i = 0; i < qTerms.length; i++) if (hay.indexOf(qTerms[i]) === -1) return false;
    for (i = 0; i < incTerms.length; i++) if (hay.indexOf(incTerms[i]) === -1) return false;
    for (i = 0; i < excTerms.length; i++) if (hay.indexOf(excTerms[i]) !== -1) return false;
    return true;
  }

  function isOn(kind, url) { return !!(state[kind] && state[kind][url]); }

  function categoryMatches(item) {
    return !currentCategory || String(item.category || "") === currentCategory;
  }

  function toggleMap(kind, url) {
    if (!state[kind] || typeof state[kind] !== "object") state[kind] = {};
    if (state[kind][url]) delete state[kind][url];
    else state[kind][url] = Date.now();
  }

  function cleanupMeta(url) {
    if (!isOn("fav", url) && !isOn("later", url)) delete state.meta[url];
  }

  function syncMeta(item) {
    if (!item || !item.url) return;
    state.meta[item.url] = item;
  }

  function updateButton(btn, act, on) {
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    if (act === "later") btn.textContent = on ? "已稍后读" : "稍后读";
    else if (act === "fav") btn.textContent = on ? "已收藏" : "收藏";
    else if (act === "read") btn.textContent = on ? "标为未读" : "标为已读";
  }

  function syncItemElement(el) {
    if (!el) return;
    var url = el.getAttribute("data-url") || "";
    if (!url) return;
    var read = isOn("read", url);
    var fav = isOn("fav", url);
    var later = isOn("later", url);
    el.classList.toggle("is-read", read);
    Array.prototype.forEach.call(el.querySelectorAll(".item-act"), function (btn) {
      var act = btn.getAttribute("data-act");
      var on = act === "read" ? read : (act === "fav" ? fav : (act === "later" ? later : false));
      updateButton(btn, act, on);
    });
  }

  function buildActionButtons() {
    var wrap = document.createElement("div");
    wrap.className = "item-actions";
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-label", "阅读操作");
    [["later", "稍后读"], ["fav", "收藏"], ["read", "标为已读"]].forEach(function (pair) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "item-act";
      b.setAttribute("data-act", pair[0]);
      b.setAttribute("aria-pressed", "false");
      b.textContent = pair[1];
      wrap.appendChild(b);
    });
    return wrap;
  }

  function buildItemEl(item, terms) {
    var el = document.createElement("article");
    el.className = "item";
    el.setAttribute("data-url", item.url);
    el.setAttribute("data-title", item.title);
    el.setAttribute("data-source", item.source);
    el.setAttribute("data-category", item.category || "");
    el.setAttribute("data-summary", item.summary || "");
    el.setAttribute("data-published", String(item.published || 0));
    el.setAttribute("data-date", item.date || "");
    el.setAttribute("data-also", (item.also || []).join("、"));

    var meta = document.createElement("div");
    meta.className = "item-meta";
    var dot = document.createElement("span");
    dot.className = "unread-dot";
    dot.setAttribute("aria-label", "未读");
    meta.appendChild(dot);
    var src = document.createElement("span");
    src.className = "chip";
    src.textContent = item.source || "";
    meta.appendChild(src);
    if (item.category) {
      var cat = document.createElement("span");
      cat.className = "chip chip-cat";
      cat.textContent = item.category;
      meta.appendChild(cat);
    }
    var time = document.createElement("time");
    time.className = "item-time";
    time.textContent = item.date || "";
    meta.appendChild(time);
    el.appendChild(meta);

    var h2 = document.createElement("h2");
    h2.className = "item-title";
    var a = document.createElement("a");
    a.href = item.url;
    a.target = "_blank";
    a.rel = "noopener noreferrer nofollow";
    highlightInto(a, item.title, terms);
    h2.appendChild(a);
    el.appendChild(h2);

    if (item.summary) {
      var p = document.createElement("p");
      p.className = "item-summary";
      highlightInto(p, item.summary, terms);
      el.appendChild(p);
    }
    if (item.also && item.also.length) {
      var also = document.createElement("p");
      also.className = "item-also";
      also.textContent = "其他来源：" + item.also.join("、");
      el.appendChild(also);
    }
    el.appendChild(buildActionButtons());
    syncItemElement(el);
    return el;
  }

  function updateCounts() {
    var unread = 0;
    if (currentMode === "page") {
      pageItems.forEach(function (el) {
        if (!isOn("read", el.getAttribute("data-url") || "")) unread++;
      });
    } else {
      currentResults.forEach(function (it) {
        if (!isOn("read", it.url)) unread++;
      });
    }
    var favCount = Object.keys(state.fav).length;
    var laterCount = Object.keys(state.later).length;
    Array.prototype.forEach.call(document.querySelectorAll("[data-count]"), function (el) {
      var k = el.getAttribute("data-count");
      el.textContent = k === "unread" ? String(unread) : (k === "fav" ? String(favCount) : (k === "later" ? String(laterCount) : "0"));
    });
  }

  function updateToolsUi() {
    if (clearBtn) {
      var hasInput = searchInput && searchInput.value.trim() !== "";
      clearBtn.hidden = !(query || kwInclude || kwExclude || currentCategory || currentFilter !== "all" || hasInput);
    }
    Array.prototype.forEach.call(document.querySelectorAll(".filter-tab"), function (tab) {
      var on = tab.getAttribute("data-filter") === currentFilter;
      tab.classList.toggle("is-active", on);
      tab.setAttribute("aria-pressed", on ? "true" : "false");
    });
    Array.prototype.forEach.call(document.querySelectorAll(".category-tab"), function (tab) {
      var on = (tab.getAttribute("data-category") || "") === currentCategory;
      tab.classList.toggle("is-active", on);
      tab.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  function applyPageHighlights(terms) {
    pageItems.forEach(function (el) {
      var titleLink = el.querySelector(".item-title a");
      var summaryEl = el.querySelector(".item-summary");
      var title = el.getAttribute("data-title") || "";
      var summary = el.getAttribute("data-summary") || "";
      if (titleLink) highlightInto(titleLink, title, terms);
      if (summaryEl) highlightInto(summaryEl, summary, terms);
    });
  }

  function applyPageFilter() {
    currentMode = "page";
    if (digestItems) digestItems.hidden = false;
    if (readerResults) readerResults.hidden = true;
    setHeading(origHeading, origSub);

    var incTerms = parseTerms(kwInclude);
    var excTerms = parseTerms(kwExclude);
    var filtering = currentFilter === "unread" || currentCategory !== "" || incTerms.length > 0 || excTerms.length > 0;
    var visible = 0;

    pageItems.forEach(function (el) {
      var item = metaFromEl(el);
      var ok = categoryMatches(item) && itemMatches(item, [], incTerms, excTerms);
      if (currentFilter === "unread" && isOn("read", item.url)) ok = false;
      el.hidden = !ok;
      if (ok) visible++;
    });
    applyPageHighlights(activeHighlightTerms());

    var pager = digestItems ? digestItems.querySelector(":scope > .pager") : null;
    if (pager) pager.hidden = filtering;
    var empty = $("page-filter-empty");
    if (empty) empty.hidden = !(filtering && pageItems.length > 0 && visible === 0);

    if (filtering && pageItems.length > 0) {
      setStatus("当前页筛选：显示 " + visible + " / " + pageItems.length + " 条" +
        (currentCategory ? " · 分类：" + currentCategory : "") +
        "；输入关键词搜索可查全部历史文章。");
    } else if (pageItems.length > 0) {
      setStatus("已读、收藏与稍后读保存在本机浏览器；输入关键词可搜索全部历史文章。");
    } else {
      setStatus("已读、收藏与稍后读保存在本机浏览器；输入关键词可搜索全部历史文章。");
    }
    updateCounts();
    updateToolsUi();
  }

  function savedItems(kind) {
    var result = [];
    Object.keys(state[kind] || {}).forEach(function (url) {
      var item = state.meta[url];
      if (item && item.url) result.push(item);
    });
    var incTerms = parseTerms(kwInclude);
    var excTerms = parseTerms(kwExclude);
    result = result.filter(function (it) {
      return categoryMatches(it) && itemMatches(it, [], incTerms, excTerms);
    });
    result.sort(function (a, b) {
      return (b.published || 0) - (a.published || 0);
    });
    return result;
  }

  function makePager(totalPages, page) {
    var nav = document.createElement("nav");
    nav.className = "pager";
    nav.setAttribute("aria-label", "分页导航");
    var pages = document.createElement("div");
    pages.className = "pager-pages";

    function go(n) {
      currentPage = n;
      renderClientResultsList();
      var top = $("content-head");
      if (top && top.scrollIntoView) top.scrollIntoView({ behavior: "smooth", block: "start" });
    }

    function btnEl(label, target, disabled, ariaLabel) {
      if (disabled) {
        var span = document.createElement("span");
        span.className = "pg-btn disabled";
        span.setAttribute("aria-disabled", "true");
        span.textContent = label;
        return span;
      }
      var b = document.createElement("button");
      b.type = "button";
      b.className = "pg-btn";
      if (ariaLabel) b.setAttribute("aria-label", ariaLabel);
      b.textContent = label;
      b.addEventListener("click", function () { go(target); });
      return b;
    }

    pages.appendChild(btnEl("‹ 上一页", page - 1, page <= 1, "上一页"));
    var nums = document.createElement("span");
    nums.className = "pager-nums";
    var set = {};
    [1, totalPages, page - 1, page, page + 1].forEach(function (n) {
      if (n >= 1 && n <= totalPages) set[n] = true;
    });
    var ordered = Object.keys(set).map(Number).sort(function (a, b) { return a - b; });
    var last = 0;
    ordered.forEach(function (n) {
      if (last && n - last > 1) {
        var ell = document.createElement("span");
        ell.className = "pg-ellipsis";
        ell.textContent = "…";
        nums.appendChild(ell);
      }
      if (n === page) {
        var cur = document.createElement("span");
        cur.className = "pg-num cur";
        cur.setAttribute("aria-current", "page");
        cur.textContent = String(n);
        nums.appendChild(cur);
      } else {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "pg-num";
        b.setAttribute("aria-label", "第 " + n + " 页");
        b.textContent = String(n);
        b.addEventListener("click", function () { go(n); });
        nums.appendChild(b);
      }
      last = n;
    });
    pages.appendChild(nums);
    pages.appendChild(btnEl("下一页 ›", page + 1, page >= totalPages, "下一页"));
    nav.appendChild(pages);

    var jump = document.createElement("form");
    jump.className = "pager-jump";
    var label = document.createElement("label");
    label.textContent = "前往第";
    var input = document.createElement("input");
    input.type = "number";
    input.min = "1";
    input.max = String(totalPages);
    input.step = "1";
    input.placeholder = "页码";
    input.setAttribute("aria-label", "输入页码");
    var totalText = document.createElement("span");
    totalText.className = "pg-total";
    totalText.textContent = "页 / 共 " + totalPages + " 页";
    var submit = document.createElement("button");
    submit.type = "submit";
    submit.textContent = "跳转";
    jump.appendChild(label);
    jump.appendChild(input);
    jump.appendChild(totalText);
    jump.appendChild(submit);
    jump.addEventListener("submit", function (e) {
      e.preventDefault();
      var n = parseInt(input.value, 10);
      if (isNaN(n)) { input.focus(); return; }
      n = Math.min(Math.max(1, n), totalPages);
      go(n);
    });
    nav.appendChild(jump);
    return nav;
  }

  function renderClientResultsList() {
    if (!readerResults) return;
    if (digestItems) digestItems.hidden = true;
    readerResults.hidden = false;
    var total = currentResults.length;
    var totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    currentPage = Math.min(Math.max(1, currentPage), totalPages);
    var start = (currentPage - 1) * PAGE_SIZE;
    var slice = currentResults.slice(start, start + PAGE_SIZE);
    var terms = activeHighlightTerms();

    readerResults.innerHTML = "";
    if (!slice.length) {
      var empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = currentEmptyText || "没有符合条件的文章。";
      readerResults.appendChild(empty);
    } else {
      slice.forEach(function (item) {
        readerResults.appendChild(buildItemEl(item, terms));
      });
      if (totalPages > 1) readerResults.appendChild(makePager(totalPages, currentPage));
    }

    var isSearch = currentMode === "search";
    var title = isSearch ? "搜索结果" : (currentFilter === "fav" ? "收藏" : "稍后读");
    var parts = [total + " 条"];
    if (total > PAGE_SIZE) parts.push("第 " + currentPage + " / " + totalPages + " 页");
    if (isSearch && query) parts.push("关键词：" + query);
    if (currentCategory) parts.push("分类：" + currentCategory);
    if (kwInclude) parts.push("包含：" + kwInclude);
    if (kwExclude) parts.push("屏蔽：" + kwExclude);
    setHeading(title, parts.join(" · "));

    if (isSearch) {
      var loaded = total ? "找到 " + total + " 条匹配文章。" : "没有找到匹配文章。";
      setStatus(loaded + " 已读、收藏与稍后读保存在本机浏览器。");
    } else {
      setStatus("已读、收藏与稍后读保存在本机浏览器；点击文章标题会自动标为已读。");
    }
    updateCounts();
    updateToolsUi();
  }

  function searchResultsNow() {
    var qTerms = parseTerms(query);
    var incTerms = parseTerms(kwInclude);
    var excTerms = parseTerms(kwExclude);
    var list = allSearchItems || [];
    return list.filter(function (item) {
      if (!categoryMatches(item)) return false;
      if (!itemMatches(item, qTerms, incTerms, excTerms)) return false;
      if (currentFilter === "unread" && isOn("read", item.url)) return false;
      if (currentFilter === "fav" && !isOn("fav", item.url)) return false;
      if (currentFilter === "later" && !isOn("later", item.url)) return false;
      return true;
    });
  }

  function refreshSearchResults(resetPage) {
    currentMode = "search";
    if (resetPage) currentPage = 1;
    currentResults = searchResultsNow();
    currentEmptyText = "没有找到匹配的文章，试试更短的关键词或清空筛选。";
    renderClientResultsList();
  }

  function refreshSaved(resetPage) {
    currentMode = "saved";
    if (resetPage) currentPage = 1;
    currentResults = savedItems(currentFilter);
    currentEmptyText = currentFilter === "fav"
      ? "还没有收藏的文章。点击文章下方的「收藏」即可加入这里。"
      : "还没有稍后读的文章。点击文章下方的「稍后读」即可加入这里。";
    renderClientResultsList();
  }

  function loadSearchIndex() {
    if (allSearchItems) return Promise.resolve(allSearchItems);
    if (indexPromise) return indexPromise;
    var ver = searchVer || String(Date.now());
    setStatus("正在加载搜索索引…");
    indexPromise = fetch(root + "search/index.json?v=" + encodeURIComponent(ver))
      .then(function (res) {
        if (!res.ok) throw new Error("HTTP " + res.status);
        return res.json();
      })
      .then(function (manifest) {
        var months = (manifest && (manifest.parts || manifest.months)) || [];
        var all = [];
        var idx = 0;
        function loadBatch() {
          if (idx >= months.length) return Promise.resolve();
          var batch = months.slice(idx, idx + 4);
          idx += 4;
          return Promise.all(batch.map(function (m) {
            return fetch(root + "search/" + m.file + "?v=" + encodeURIComponent(ver))
              .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
              });
          })).then(function (groups) {
            groups.forEach(function (rows) {
              if (Array.isArray(rows)) rows.forEach(function (x) { all.push(metaFromIndex(x)); });
            });
            return loadBatch();
          });
        }
        return loadBatch().then(function () {
          all.sort(function (a, b) { return (b.published || 0) - (a.published || 0); });
          allSearchItems = all;
          return all;
        });
      })
      .catch(function (err) {
        indexPromise = null;
        throw err;
      });
    return indexPromise;
  }

  async function runSearch(resetPage) {
    currentMode = "search";
    if (digestItems) digestItems.hidden = true;
    if (readerResults) readerResults.hidden = false;
    if (resetPage) currentPage = 1;
    if (!allSearchItems) {
      if (headingEl) headingEl.textContent = "搜索结果";
      if (subEl) subEl.textContent = "正在加载搜索索引…";
      if (readerResults) {
        readerResults.innerHTML = "";
        var loading = document.createElement("p");
        loading.className = "empty";
        loading.textContent = "正在加载全站搜索索引…";
        readerResults.appendChild(loading);
      }
    }
    try {
      await loadSearchIndex();
      refreshSearchResults(resetPage);
    } catch (err) {
      currentResults = [];
      currentEmptyText = "搜索索引暂时不可用：" + (err && err.message ? err.message : "读取失败");
      renderClientResultsList();
    }
  }

  function showPageView() {
    currentMode = "page";
    if (digestItems) digestItems.hidden = false;
    if (readerResults) readerResults.hidden = true;
    applyPageFilter();
  }

  function setFilter(kind) {
    currentFilter = kind;
    currentPage = 1;
    updateToolsUi();
    if (query) {
      if (allSearchItems) refreshSearchResults(true);
      else runSearch(true);
      return;
    }
    if (kind === "fav" || kind === "later") {
      currentMode = "saved";
      refreshSaved(true);
      return;
    }
    showPageView();
  }

  function setCategory(category) {
    currentCategory = category || "";
    currentPage = 1;
    updateToolsUi();
    if (query) {
      if (allSearchItems) refreshSearchResults(true);
      else runSearch(true);
      return;
    }
    if (currentFilter === "fav" || currentFilter === "later") {
      currentMode = "saved";
      refreshSaved(true);
      return;
    }
    showPageView();
  }

  function refreshCurrentView(resetPage) {
    if (query) {
      if (allSearchItems) refreshSearchResults(resetPage);
      else runSearch(resetPage);
      return;
    }
    if (currentFilter === "fav" || currentFilter === "later") {
      currentMode = "saved";
      refreshSaved(resetPage);
      return;
    }
    showPageView();
  }

  function clearAll() {
    query = "";
    kwInclude = "";
    kwExclude = "";
    currentFilter = "all";
    currentCategory = "";
    currentPage = 1;
    if (searchInput) searchInput.value = "";
    if (includeInput) includeInput.value = "";
    if (excludeInput) excludeInput.value = "";
    showPageView();
  }

  function submitSearch() {
    query = searchInput ? searchInput.value.trim() : "";
    currentPage = 1;
    updateToolsUi();
    if (query) {
      runSearch(true);
    } else if (currentFilter === "fav" || currentFilter === "later") {
      currentMode = "saved";
      refreshSaved(true);
    } else {
      showPageView();
    }
  }

  function markRead(el) {
    if (!el) return;
    var url = el.getAttribute("data-url") || "";
    if (!url || isOn("read", url)) return;
    toggleMap("read", url);
    saveState();
    var all = document.querySelectorAll('.item[data-url]');
    Array.prototype.forEach.call(all, function (x) {
      if ((x.getAttribute("data-url") || "") === url) syncItemElement(x);
    });
    updateCounts();
    if (currentMode === "page" && currentFilter === "unread") applyPageFilter();
    else if (currentMode === "search" && (currentFilter === "unread" || currentFilter === "fav" || currentFilter === "later")) refreshSearchResults(false);
    else if (currentMode === "saved") refreshSaved(false);
  }

  function handleAction(act, el) {
    var item = metaFromEl(el);
    if (!item.url) return;
    if (act === "read") {
      toggleMap("read", item.url);
    } else if (act === "fav") {
      toggleMap("fav", item.url);
      if (isOn("fav", item.url)) syncMeta(item);
      else cleanupMeta(item.url);
    } else if (act === "later") {
      toggleMap("later", item.url);
      if (isOn("later", item.url)) syncMeta(item);
      else cleanupMeta(item.url);
    } else {
      return;
    }
    saveState();
    Array.prototype.forEach.call(document.querySelectorAll('.item[data-url]'), function (x) {
      if ((x.getAttribute("data-url") || "") === item.url) syncItemElement(x);
    });
    refreshCurrentView(false);
  }

  document.addEventListener("click", function (e) {
    var target = e.target;
    if (!target || !target.closest) return;
    var actBtn = target.closest(".item-act");
    if (actBtn) {
      var itemEl = actBtn.closest(".item");
      if (!itemEl) return;
      e.preventDefault();
      handleAction(actBtn.getAttribute("data-act"), itemEl);
      return;
    }
    var link = target.closest(".item-title a");
    if (link) {
      var row = link.closest(".item");
      if (row) markRead(row);
    }
  });

  if (searchForm) {
    searchForm.addEventListener("submit", function (e) {
      e.preventDefault();
      submitSearch();
    });
  }
  if (searchInput) {
    searchInput.addEventListener("input", function () {
      var v = searchInput.value.trim();
      updateToolsUi();
      if (!v && query) {
        query = "";
        currentPage = 1;
        if (currentFilter === "fav" || currentFilter === "later") {
          currentMode = "saved";
          refreshSaved(true);
        } else {
          showPageView();
        }
      }
    });
  }
  if (clearBtn) clearBtn.addEventListener("click", clearAll);

  var kwTimer = null;
  function onKeywordInput() {
    kwInclude = includeInput ? includeInput.value.trim() : "";
    kwExclude = excludeInput ? excludeInput.value.trim() : "";
    updateToolsUi();
    if (kwTimer) clearTimeout(kwTimer);
    kwTimer = setTimeout(function () {
      currentPage = 1;
      refreshCurrentView(true);
    }, 180);
  }
  if (includeInput) includeInput.addEventListener("input", onKeywordInput);
  if (excludeInput) excludeInput.addEventListener("input", onKeywordInput);

  Array.prototype.forEach.call(document.querySelectorAll(".filter-tab"), function (tab) {
    tab.addEventListener("click", function () {
      setFilter(tab.getAttribute("data-filter") || "all");
    });
  });

  Array.prototype.forEach.call(document.querySelectorAll(".category-tab"), function (tab) {
    tab.addEventListener("click", function () {
      setCategory(tab.getAttribute("data-category") || "");
    });
  });

  pageItems.forEach(syncItemElement);
  updateToolsUi();
  updateCounts();
  showPageView();
})();