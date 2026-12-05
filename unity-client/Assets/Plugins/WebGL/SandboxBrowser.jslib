mergeInto(LibraryManager.library, {
  // 仅传递 Unity 当前席位的回放投影，网页操作回到同一个客户端。
  QiongtuAgentBoard: function (receiverPointer, statePointer) {
    var frame = document.getElementById("qiongtu-agent-board");
    if (!frame || !frame.contentWindow) return 0;
    var state = UTF8ToString(statePointer);
    var receiver = UTF8ToString(receiverPointer);
    frame.qiongtuState = state;
    if (!state) frame.qiongtuHistoryRead = null;
    frame.qiongtuAction = function (action) { SendMessage(receiver, "ReceiveAgentBoardAction", action); };
    document.getElementById("qiongtu-agent-dock").hidden = !state;
    if (frame.contentWindow.renderQiongtuBoard) frame.contentWindow.renderQiongtuBoard(state);
    return 1;
  },
  // 中文草稿交给浏览器原生输入法处理，确认后再交回当前面板。
  QiongtuEditTestDraft: function (receiverPointer, labelPointer, draftPointer, limit) {
    if (document.getElementById("qiongtu-test-draft")) return;
    var receiver = UTF8ToString(receiverPointer);
    var dialog = document.createElement("dialog");
    dialog.id = "qiongtu-test-draft";
    dialog.setAttribute("aria-labelledby", "qiongtu-test-draft-title");
    dialog.style.cssText = "box-sizing:border-box;width:min(28rem,90vw);padding:18px;color:#e0e8d7;background:#182621;border:1px solid #71866e;border-radius:5px;text-align:left";
    var label = document.createElement("label");
    label.id = "qiongtu-test-draft-title";
    label.htmlFor = "qiongtu-test-draft-input";
    label.textContent = UTF8ToString(labelPointer);
    var input = document.createElement("textarea");
    input.id = label.htmlFor;
    input.lang = "zh-CN";
    input.rows = 4;
    input.maxLength = limit;
    input.value = UTF8ToString(draftPointer);
    input.style.cssText = "display:block;box-sizing:border-box;width:100%;margin:10px 0;padding:8px;color:#e0e8d7;background:#102322;font:inherit;resize:vertical";
    var cancel = document.createElement("button");
    cancel.textContent = "取消";
    cancel.onclick = function () { dialog.close(); };
    var confirm = document.createElement("button");
    confirm.textContent = "确定";
    confirm.style.marginLeft = "8px";
    confirm.onclick = function () {
      SendMessage(receiver, "ReceiveTestDraft", input.value);
      dialog.close();
    };
    dialog.append(label, input, cancel, confirm);
    ["keydown", "keypress", "keyup"].forEach(function (type) {
      dialog.addEventListener(type, function (event) { event.stopPropagation(); });
    });
    dialog.addEventListener("close", function () { dialog.remove(); });
    (document.fullscreenElement || document.body).appendChild(dialog);
    dialog.showModal();
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  },

  // 历史请求使用当前席位令牌，令牌不进入调度台数据或 DOM。
  QiongtuReadDispatchHistory: function (urlPointer, tokenPointer) {
    var frame = document.getElementById("qiongtu-agent-board");
    if (!frame || !frame.qiongtuState) return;
    var state = JSON.parse(frame.qiongtuState);
    var read = {};
    frame.qiongtuHistoryRead = read;
    function publish(result) {
      if (frame.qiongtuHistoryRead !== read) return;
      read.result = result;
      if (frame.contentWindow.renderQiongtuDispatchHistory) frame.contentWindow.renderQiongtuDispatchHistory(result);
    }
    fetch(UTF8ToString(urlPointer), {
      headers: {Authorization: "Bearer " + UTF8ToString(tokenPointer)},
      credentials: "omit", cache: "no-store", redirect: "error", signal: AbortSignal.timeout(10000)
    }).then(function (response) {
      if (!response.ok) throw new Error("调度记录读取失败");
      return response.json();
    }).then(publish).catch(function () {
      publish({branch_id: state.branch, side: state.seat, unavailable: true});
    });
  },

  // 切换席位或分支时丢弃旧窗口，避免草稿回填到其他席位。
  QiongtuCloseTestDraft: function () {
    var dialog = document.getElementById("qiongtu-test-draft");
    if (dialog && dialog.open) dialog.close();
  },

  // 同源的不同部署目录分别保存，查询参数和入口文件名不改变存档目录。
  $QiongtuStoragePrefix: function () {
    var pathname = window.location.pathname;
    return "qiongtu:sandbox:v1:" + pathname.substring(0, pathname.lastIndexOf("/") + 1) + ":";
  },

  // 返回字符串由 Unity 的互操作层释放。
  $QiongtuReturnString: function (value) {
    var pointer = _malloc(lengthBytesUTF8(value) + 1);
    stringToUTF8(value, pointer, lengthBytesUTF8(value) + 1);
    return pointer;
  },

  QiongtuStorageWrite__deps: ["$QiongtuStoragePrefix", "$QiongtuReturnString"],
  QiongtuStorageWrite: function (idPointer, contentPointer) {
    try {
      var id = UTF8ToString(idPointer);
      if (!/^[0-9a-f]{32}$/.test(id)) return QiongtuReturnString("存档编号无效");
      var key = QiongtuStoragePrefix() + id;
      if (window.localStorage.getItem(key) !== null) return QiongtuReturnString("存档编号已存在，未覆盖原记录");
      window.localStorage.setItem(key, UTF8ToString(contentPointer));
      return QiongtuReturnString("");
    } catch (error) {
      return QiongtuReturnString("站点存储不可用或空间不足，请检查浏览器的站点数据设置");
    }
  },

  QiongtuStorageRead__deps: ["$QiongtuStoragePrefix", "$QiongtuReturnString"],
  QiongtuStorageRead: function () {
    var result = { records: [], warning: "" };
    try {
      var prefix = QiongtuStoragePrefix();
      var storage = window.localStorage;
      for (var index = 0; index < storage.length; index++) {
        var key = storage.key(index);
        if (key && key.indexOf(prefix) === 0) {
          result.records.push({ id: key.substring(prefix.length), content: storage.getItem(key) });
        }
      }
    } catch (error) {
      result.warning = "无法读取浏览器存档，请检查站点存储是否被禁用";
    }
    return QiongtuReturnString(JSON.stringify(result));
  },

  $QiongtuSettingsKey: function () {
    var pathname = window.location.pathname;
    return "qiongtu:settings:v1:" + pathname.substring(0, pathname.lastIndexOf("/") + 1);
  },
  QiongtuSettingsRead__deps: ["$QiongtuSettingsKey", "$QiongtuReturnString"],
  QiongtuSettingsRead: function () {
    var result = { content: "", warning: "" };
    try { result.content = window.localStorage.getItem(QiongtuSettingsKey()) || ""; }
    catch (error) { result.warning = "无法读取本机设置，请检查浏览器站点存储权限"; }
    return QiongtuReturnString(JSON.stringify(result));
  },
  QiongtuSettingsWrite__deps: ["$QiongtuSettingsKey", "$QiongtuReturnString"],
  QiongtuSettingsWrite: function (contentPointer) {
    try { window.localStorage.setItem(QiongtuSettingsKey(), UTF8ToString(contentPointer)); return QiongtuReturnString(""); }
    catch (error) { return QiongtuReturnString("设置写入失败：站点存储不可用或空间不足，草稿已保留"); }
  },

  QiongtuExit: function () {
    // 离开当前调用栈后再释放引擎，避免退出时仍有托管调用正在执行。
    window.setTimeout(function () { window.dispatchEvent(new Event("qiongtu-exit")); }, 0);
  }
});
