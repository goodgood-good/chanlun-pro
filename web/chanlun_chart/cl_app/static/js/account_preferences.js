(function (root) {
  "use strict";

  var SCHEMA = "chanlun-account-chart-preferences/v1";
  var CACHE_PREFIX = "chanlun_account_preferences_v1:";
  var bootstrap = root.__CHANLUN_ACCOUNT_PREFERENCES__;
  var enabled = !!(
    bootstrap &&
    bootstrap.account_key &&
    bootstrap.preferences &&
    bootstrap.preferences.schema === SCHEMA
  );
  var cacheKey = enabled
    ? CACHE_PREFIX + bootstrap.account_key
    : "";
  var values = {};
  var dirty = false;
  var dirtyKeyVersions = {};
  var mutationSerial = 0;
  var saveTimer = null;
  var savePromise = null;
  var device = root.WorkspaceDevice;
  function preferenceKey(key) { return device ? device.preferenceKey(key) : key; }

  function storageGet(key) {
    try { return root.localStorage.getItem(key); }
    catch (_) { return null; }
  }

  function storageSet(key, value) {
    try { root.localStorage.setItem(key, String(value)); return true; }
    catch (_) { return false; }
  }

  function storageRemove(key) {
    try { root.localStorage.removeItem(key); return true; }
    catch (_) { return false; }
  }

  function isApprovedKey(key) {
    if (['phone_tv_chart','phone_chart_menu_width','phone_chart_menu_collapsed'].indexOf(key) !== -1) return true;
    return key === "tv_chart" ||
      key === "chart_menu_width" ||
      key === "chart_menu_collapsed" ||
      /^cl_show_config_[1-4]_[A-Za-z0-9_]{1,10}$/.test(key) ||
      /^cl_independent_drawings_[1-4]$/.test(key);
  }

  function cloneValues(source) {
    var output = {};
    if (!source || typeof source !== "object" || Array.isArray(source)) return output;
    Object.keys(source).forEach(function (key) {
      if (isApprovedKey(key) && typeof source[key] === "string") {
        output[key] = source[key];
      }
    });
    return output;
  }

  function localApprovedKeys() {
    var keys = [
      "tv_chart",
      "chart_menu_width",
      "chart_menu_collapsed",
    ];
    try {
      for (var i = 0; i < root.localStorage.length; i += 1) {
        var key = root.localStorage.key(i);
        if (key && isApprovedKey(key) && keys.indexOf(key) === -1) keys.push(key);
      }
    } catch (_) { /* 存储枚举是可选的。 */ }
    return keys;
  }

  function readAccountCache() {
    if (!cacheKey) return null;
    try {
      var parsed = JSON.parse(storageGet(cacheKey) || "null");
      if (!parsed || parsed.schema !== SCHEMA || !parsed.pending) return null;
      var cachedValues = cloneValues(parsed.values);
      var changedKeys = Array.isArray(parsed.changedKeys)
        ? parsed.changedKeys.filter(isApprovedKey)
        : Object.keys(cachedValues);
      return { values: cachedValues, changedKeys: changedKeys, hasChangedKeys: Array.isArray(parsed.changedKeys) };
    } catch (_) {
      return null;
    }
  }

  function writeAccountCache(pending) {
    if (!cacheKey) return;
    storageSet(cacheKey, JSON.stringify({
      schema: SCHEMA,
      pending: pending === true,
      changedKeys: Object.keys(dirtyKeyVersions),
      values: values
    }));
  }

  function applyAccountValues(nextValues) {
    var active = function (key) { return !device || device.isCurrentKey(key); };
    localApprovedKeys().filter(active).forEach(storageRemove);
    Object.keys(nextValues).forEach(function (key) {
      if (active(key)) storageSet(key, nextValues[key]);
    });
    if (device && device.isPhone && storageGet('phone_tv_chart') === null) {
      // 将通用默认设置应用到第一个手机视图中，无需导入桌面分屏选项，也无需修改其持久化的偏好设置。
      var inherited = {};
      try {
        var desktop = JSON.parse(nextValues.tv_chart || '{}');
        Object.keys(desktop).forEach(function (key) {
          if (key === 'theme' || key === 'market' || /_code$|_interval_1$/.test(key)) inherited[key] = desktop[key];
        });
      } catch (_) {}
      inherited.chart_layout_type = 'single';
      storageSet('phone_tv_chart', JSON.stringify(inherited));
    }
  }

  function csrfToken() {
    var meta = root.document && root.document.querySelector
      ? root.document.querySelector('meta[name="csrf-token"]')
      : null;
    return meta && meta.content ? meta.content : "";
  }

  function saveNow() {
    if (!enabled || !dirty || typeof root.fetch !== "function") {
      return savePromise || Promise.resolve(false);
    }
    if (savePromise) {
      return savePromise.then(function () { return dirty ? saveNow() : true; });
    }

    var sentVersions = {};
    Object.keys(dirtyKeyVersions).forEach(function (key) {
      sentVersions[key] = dirtyKeyVersions[key];
    });
    var changedKeys = Object.keys(sentVersions);
    dirty = false;
    var snapshot = cloneValues(values);
    writeAccountCache(true);
    var headers = { "Content-Type": "application/json", "Accept": "application/json" };
    var token = csrfToken();
    if (token) headers["X-CSRFToken"] = token;
    var failed = false;
    savePromise = root.fetch("/api/chart/preferences", {
      method: "PUT",
      credentials: "same-origin",
      cache: "no-store",
      keepalive: true,
      headers: headers,
      body: JSON.stringify({
        schema: SCHEMA,
        values: snapshot,
        merge: true,
        changed_keys: changedKeys
      })
    }).then(function (response) {
      if (!response.ok) throw new Error("chart preferences save failed: " + response.status);
      return response.json();
    }).then(function (payload) {
      if (!payload || payload.ok !== true) throw new Error("chart preferences save rejected");
      changedKeys.forEach(function (key) {
        if (dirtyKeyVersions[key] === sentVersions[key]) delete dirtyKeyVersions[key];
      });
      dirty = Object.keys(dirtyKeyVersions).length > 0;
      if (!dirty) writeAccountCache(false);
      return true;
    }).catch(function (error) {
      failed = true;
      dirty = true;
      writeAccountCache(true);
      if (root.console && typeof root.console.warn === "function") {
        root.console.warn("[AccountPreferences] save failed", error);
      }
      return false;
    }).finally(function () {
      savePromise = null;
      // // 重试在成功飞行保存期间到达的新更改。
      // 网络故障信息会保留在账户特定的缓存中，并在下次用户change/page访问时重新尝试处理，从而避免陷入重复的重试循环。
      if (dirty && !failed && !saveTimer) scheduleSave();
    });
    return savePromise;
  }

  function scheduleSave() {
    if (!enabled) return;
    if (saveTimer !== null) root.clearTimeout(saveTimer);
    saveTimer = root.setTimeout(function () {
      saveTimer = null;
      saveNow();
    }, 250);
  }

  function setItem(key, value) {
    key = preferenceKey(key);
    if (!isApprovedKey(key)) return storageSet(key, value);
    var normalized = String(value);
    storageSet(key, normalized);
    if (!enabled) return true;
    if (values[key] === normalized) return true;
    values[key] = normalized;
    dirtyKeyVersions[key] = ++mutationSerial;
    dirty = true;
    writeAccountCache(true);
    scheduleSave();
    return true;
  }

  function removeItem(key) {
    key = preferenceKey(key);
    storageRemove(key);
    if (!enabled || !isApprovedKey(key) || !Object.prototype.hasOwnProperty.call(values, key)) {
      return true;
    }
    delete values[key];
    dirtyKeyVersions[key] = ++mutationSerial;
    dirty = true;
    writeAccountCache(true);
    scheduleSave();
    return true;
  }

  function flush() {
    if (saveTimer !== null) {
      root.clearTimeout(saveTimer);
      saveTimer = null;
    }
    return saveNow();
  }

  function waitBrieflyForSave() {
    return new Promise(function (resolve) {
      var completed = false;
      var timeoutId = root.setTimeout(function () {
        if (completed) return;
        completed = true;
        resolve(false);
      }, 600);
      Promise.resolve(flush()).then(function (result) {
        if (completed) return;
        completed = true;
        root.clearTimeout(timeoutId);
        resolve(result);
      }, function () {
        if (completed) return;
        completed = true;
        root.clearTimeout(timeoutId);
        resolve(false);
      });
    });
  }

  if (enabled) {
    var serverValues = cloneValues(bootstrap.preferences.values);
    var pendingCache = readAccountCache();
    // 待处理的每个账户快照表示服务器尚未确认的用户变更。在重新加载时，这个快照必须能够取代旧的服务器快照。否则，由于临时的网络故障，设置将会被回退到之前的值。
    if (pendingCache) {
      // 那些尚未被删除的缓存记录仍然存在。因此，所有服务器密钥都被视为已更改，这样在合并过程中，缺失的本地密钥就会被移除。
      var pendingKeys = pendingCache.changedKeys.concat(
        pendingCache.hasChangedKeys ? [] : Object.keys(serverValues).filter(function (key) {
          return !Object.prototype.hasOwnProperty.call(pendingCache.values, key);
        })
      );
      values = cloneValues(serverValues);
      pendingKeys.forEach(function (key) {
        if (Object.prototype.hasOwnProperty.call(pendingCache.values, key)) values[key] = pendingCache.values[key];
        else delete values[key];
        dirtyKeyVersions[key] = ++mutationSerial;
      });
      dirty = true;
    } else if (bootstrap.exists === true) {
      values = serverValues;
    }
    applyAccountValues(values);
    writeAccountCache(dirty);
    if (dirty) scheduleSave();

    if (typeof root.addEventListener === "function") {
      root.addEventListener("pagehide", function () { flush(); });
    }
  }

  function getItem(key) {
    return storageGet(preferenceKey(key));
  }

  root.AccountPreferences = {
    schema: SCHEMA,
    enabled: enabled,
    username: enabled ? String(bootstrap.username || "") : "",
    isApprovedKey: isApprovedKey,
    getItem: getItem,
    setItem: setItem,
    removeItem: removeItem,
    captureTvChart: function () {
      var raw = getItem("tv_chart");
      if (raw !== null) setItem("tv_chart", raw);
      return raw;
    },
    flush: flush,
    reloadAfterSave: function () {
      return waitBrieflyForSave().finally(function () { root.location.reload(); });
    },
    navigateAfterSave: function (url, replace) {
      return waitBrieflyForSave().finally(function () {
        if (replace) root.location.replace(url);
        else root.location.assign(url);
      });
    }
  };
  if (typeof root.dispatchEvent === 'function' && typeof root.CustomEvent === 'function') {
    root.dispatchEvent(new root.CustomEvent('workspace-preferences-ready'));
  }
})(typeof window !== "undefined" ? window : globalThis);
