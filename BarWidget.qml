import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model

BarWidget {
  id: root
  moduleName: "io.github.moistpalone.gardecam"

  // ---------------------------------------------------------------- popup contract

  property bool popupOpen: false
  readonly property bool opened: root.popupOpen

  function open() { root.popupOpen = true }
  function close() { root.popupOpen = false }

  // ---------------------------------------------------------------- configuration

  function cleanSetting(value, maxLength) {
    return String(value || "").replace(/[\r\n\x00]/g, "").replace(/^ +| +$/g, "").substring(0, maxLength)
  }

  readonly property string homeDir: String(Quickshell.env("HOME") || "")
  readonly property string bundledScript: decodeURIComponent(String(Qt.resolvedUrl("run-gardecam.sh")).replace(/^file:\/\//, ""))
  readonly property string mediaDir: {
    var v = root.cleanSetting(root.setting("mediaDir", ""), 240)
    return v !== "" ? v : root.homeDir + "/Pictures/GardePro"
  }
  readonly property string commandPath: {
    var v = root.cleanSetting(root.setting("commandPath", ""), 240)
    return v !== "" ? v : root.bundledScript
  }
  readonly property string bleMac: root.cleanSetting(root.setting("bleMac", ""), 32)
  readonly property string iface: root.cleanSetting(root.setting("iface", ""), 32)
  readonly property int maxSeconds: {
    var n = parseInt(String(root.setting("maxSeconds", 900)), 10)
    return isFinite(n) && n >= 60 && n <= 7200 ? n : 900
  }

  // ---------------------------------------------------------------- job state

  // Plain property bound to the Process so `omarchy agent look --set running=true`
  // can preview the busy pill without starting a real transfer.
  property bool running: jobProcess.running
  property string jobKind: ""           // "sync" or "inspect"
  property bool errorState: false
  property bool stopping: false
  property bool wifiRestoring: false
  property bool wifiWarning: false
  property string phase: ""            // "", "waking", "joining", "connected", "restoring"
  readonly property string phaseText: {
    if (root.stopping || root.wifiRestoring || root.phase === "restoring") return strings.t("phase.restoring")
    if (root.jobKind === "sync" && root.progressTotal > 0 && root.phase !== "waking" && root.phase !== "joining") {
      return strings.t("phase.downloading")
        .arg(Commons.I18n.formatNumber(root.progressDone))
        .arg(Commons.I18n.formatNumber(root.progressTotal))
    }
    if (root.phase === "waking") return strings.t("phase.waking")
    if (root.phase === "joining") return strings.t("phase.joining")
    if (root.phase === "connected") return strings.t("phase.connected")
    return strings.t("status.starting")
  }
  property string resultText: ""
  property string lastStderr: ""
  property bool completeSeen: false
  property int completeDownloaded: 0
  property int completeFailed: 0
  property int completeSeconds: 0
  property int progressDone: 0
  property int progressTotal: 0
  property var logLines: []

  // Last camera status (from inspect or sync status event)
  property bool hasCardInfo: false
  property real batteryPct: -1
  property real batteryMv: -1
  property real sdUsedMb: 0
  property real sdTotalMb: 0
  property int cardPhotos: 0
  property int cardVideos: 0
  property int cardPending: 0

  readonly property color fg: Commons.Color.popups.text
  readonly property color mutedFg: Qt.darker(Commons.Color.popups.text, 1.45)
  readonly property real progressFraction: root.progressTotal > 0
    ? Math.max(0, Math.min(1, root.progressDone / root.progressTotal))
    : 0

  readonly property string headlineText: {
    if (root.running) return root.phaseText
    return root.resultText !== "" ? root.resultText : strings.t("status.ready")
  }

  // ---------------------------------------------------------------- actions

  function notify(headline, body, urgency) {
    Quickshell.execDetached(Model.notificationArgs({
      headline: headline,
      body: body,
      urgency: urgency,
      fallbackTitle: strings.t("widget.title"),
      mediaDir: root.mediaDir
    }))
  }

  function openFolder() {
    Quickshell.execDetached(["xdg-open", root.mediaDir])
  }

  function resetJobState(kind) {
    root.jobKind = kind
    root.errorState = false
    root.stopping = false
    root.wifiRestoring = false
    root.wifiWarning = false
    root.completeSeen = false
    root.completeDownloaded = 0
    root.completeFailed = 0
    root.completeSeconds = 0
    root.progressDone = 0
    root.progressTotal = 0
    root.phase = ""
    root.resultText = ""
    root.lastStderr = ""
    root.logLines = []
  }

  function targetArgs() {
    var args = ["--out=" + root.mediaDir]
    if (root.bleMac !== "") args.push("--ble-mac=" + root.bleMac)
    if (root.iface !== "") args.push("--iface=" + root.iface)
    return args
  }

  function startSync() {
    if (jobProcess.running) return
    resetJobState("sync")
    root.notify(strings.t("notify.startedTitle"), strings.t("notify.startedBody"), "low")
    jobProcess.command = [root.commandPath, "sync"]
      .concat(root.targetArgs(), [
        "--max-seconds", String(root.maxSeconds),
        "--retries", "2",
        "--json-progress"
      ])
    jobProcess.running = true
  }

  function startInspect() {
    if (jobProcess.running) return
    resetJobState("inspect")
    jobProcess.command = [root.commandPath, "inspect"]
      .concat(root.targetArgs(), [
        "--samples", "0",
        "--retries", "1",
        "--json-progress"
      ])
    jobProcess.running = true
  }

  function stopJob() {
    if (!jobProcess.running || root.stopping) return
    root.stopping = true
    root.phase = "restoring"
    // SIGTERM triggers gardecam's KeyboardInterrupt handler -> finally blocks
    // restore home Wi-Fi cleanly. Escalate only if it is stuck.
    jobProcess.signal(15)
    forceKillTimer.restart()
  }

  // Called by the host bar or shell when popout routing closes this widget.
  function closeForPopoutSwitch() {
    root.close()
  }

  // ---------------------------------------------------------------- output handling

  function applyEvent(ev) {
    if (ev.event === "stage") {
      if (ev.stage === "waking") root.phase = "waking"
      else if (ev.stage === "joining") root.phase = "joining"
      else if (ev.stage === "connected") root.phase = "connected"
      else if (ev.stage === "restoring") {
        root.wifiRestoring = true
        root.phase = "restoring"
      } else if (ev.stage === "restored") {
        root.wifiRestoring = false
      }
    } else if (ev.event === "plan") {
      root.progressTotal = ev.files
      root.progressDone = 0
    } else if (ev.event === "progress") {
      root.progressDone = ev.done
      root.progressTotal = ev.total
    } else if (ev.event === "status") {
      root.hasCardInfo = true
      root.batteryPct = ev.batteryPct
      root.batteryMv = ev.batteryMv
      root.sdUsedMb = ev.sdUsedMb
      root.sdTotalMb = ev.sdTotalMb
      root.cardPhotos = ev.photos
      root.cardVideos = ev.videos
      root.cardPending = ev.pending
    } else if (ev.event === "complete") {
      root.completeSeen = true
      root.completeDownloaded = ev.downloaded
      root.completeFailed = ev.failed
      root.completeSeconds = ev.seconds
    }
  }

  function handleLine(line, isError) {
    var raw = String(line === undefined || line === null ? "" : line)
    if (!isError) {
      var ev = Model.parseEventLine(raw)
      if (ev) {
        applyEvent(ev)
        return
      }
      // Never dump raw protocol lines into the visible log.
      if (raw.indexOf(Model.EVENT_PREFIX) === 0) return
    }
    if (isError) {
      var errLine = Model.cleanLine(raw, 200)
      if (errLine !== "") root.lastStderr = errLine
    }
    if (raw.indexOf("WARNING: Wi-Fi") !== -1) root.wifiWarning = true
    root.logLines = Model.pushLog(root.logLines, raw, 40)
  }

  function finishJob(exitCode) {
    forceKillTimer.stop()
    var wasStopping = root.stopping
    var kind = root.jobKind
    root.stopping = false
    root.wifiRestoring = false

    var summary = ""
    if (exitCode === 0) {
      root.errorState = false
      if (kind === "sync") {
        if (root.completeFailed > 0) {
          summary = strings.tn("result.partial", root.completeDownloaded)
            .arg(Commons.I18n.formatNumber(root.completeDownloaded))
            .arg(Commons.I18n.formatNumber(root.completeFailed))
          root.resultText = summary
          root.notify(strings.t("notify.doneTitle"), summary, "normal")
        } else if (root.completeDownloaded > 0) {
          summary = strings.tn("result.downloaded", root.completeDownloaded)
            .arg(Commons.I18n.formatNumber(root.completeDownloaded))
            .arg(Commons.I18n.formatNumber(root.completeSeconds))
          root.resultText = summary
          root.notify(strings.t("notify.doneTitle"), summary, "low")
        } else {
          summary = strings.t("result.upToDate")
          root.resultText = summary
          root.notify(strings.t("notify.doneTitle"), summary, "low")
        }
      } else {
        summary = strings.t("result.inspectDone")
        root.resultText = summary
      }
    } else if (wasStopping || exitCode === 130 || exitCode === 143) {
      root.errorState = false
      summary = strings.t("status.stopped")
      root.resultText = summary
      root.notify(strings.t("notify.stoppedTitle"), summary, "low")
    } else {
      root.errorState = true
      var detail = root.lastStderr ? Model.plainSafe(root.lastStderr, 120) : ""
      if (kind === "sync") {
        summary = detail !== "" ? detail : strings.t("result.failed").arg(Commons.I18n.formatNumber(exitCode))
        root.resultText = summary
        root.notify(strings.t("notify.failedTitle"), summary, "normal")
      } else {
        summary = detail !== "" ? detail : strings.t("result.inspectFailed").arg(Commons.I18n.formatNumber(exitCode))
        root.resultText = summary
        root.notify(strings.t("notify.failedTitle"), summary, "normal")
      }
    }

    if (root.wifiWarning) {
      root.resultText = Model.plainSafe(strings.t("result.wifiCheck").arg(root.resultText), 160)
    }
    root.logLines = Model.pushLog(root.logLines, summary, 40)
  }

  // If the widget is unloaded (theme/shell reload), ask the backend to stop
  // cleanly so its finally block restores home Wi-Fi.
  Component.onDestruction: {
    try {
      if (jobProcess && jobProcess.running) jobProcess.signal(15)
    } catch (e) {
      // Child process object may already be torn down during shell unload.
    }
  }

  Process {
    id: jobProcess
    running: false
    command: []
    stdout: SplitParser {
      onRead: function(line) { root.handleLine(line, false) }
    }
    stderr: SplitParser {
      onRead: function(line) { root.handleLine(line, true) }
    }
    onExited: function(exitCode) {
      // Defer one turn so every trailing SplitParser line has been applied.
      Qt.callLater(function(code) { root.finishJob(code) }, exitCode)
    }
  }

  Timer {
    id: forceKillTimer
    interval: 30000
    repeat: false
    running: false
    onTriggered: if (jobProcess.running) jobProcess.signal(9)
  }

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  // ---------------------------------------------------------------- bar pill

  implicitWidth: root.vertical ? root.barSize : button.implicitWidth
  implicitHeight: root.vertical ? button.implicitHeight : root.barSize

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    slotSize: Style.bar.statusSlot
    // md-camera-wireless idle, md-sync while working
    text: root.running ? "󰓦" : "󰶶"
    labelText: {
      if (!root.running) return ""
      if (root.jobKind === "sync" && root.progressTotal > 0 && !root.wifiRestoring) {
        return Commons.I18n.formatNumber(root.progressDone) + "/" + Commons.I18n.formatNumber(root.progressTotal)
      }
      return "…"
    }
    active: root.errorState
    tooltipText: Model.tooltipFor({
      running: root.running,
      phaseText: root.phaseText,
      failed: root.errorState,
      idleText: strings.t("tooltip.idle"),
      runningTemplate: strings.t("tooltip.running"),
      failedText: strings.t("tooltip.failed")
    })

    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) {
        root.startSync()
      } else if (mouseButton === Qt.MiddleButton) {
        root.openFolder()
      } else {
        root.popupOpen = !root.popupOpen
      }
    }
  }

  // ---------------------------------------------------------------- detail popup

  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    contentWidth: popup.fittedContentWidth(Style.space(390))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      width: parent.width
      spacing: Style.space(10)

      // Header
      Row {
        width: parent.width
        spacing: Style.space(10)

        Text {
          textFormat: Text.PlainText
          text: "󰶶"
          color: Commons.Color.accent
          font.family: Style.font.family
          font.pixelSize: Style.font.heading
          anchors.verticalCenter: parent.verticalCenter
        }

        Column {
          width: parent.width - Style.space(28)
          spacing: Style.space(2)
          anchors.verticalCenter: parent.verticalCenter

          Text {
            textFormat: Text.PlainText
            text: strings.t("widget.title")
            color: root.fg
            font.family: Style.font.family
            font.pixelSize: Style.font.title
            font.bold: true
            width: parent.width
            elide: Text.ElideRight
          }

          Text {
            textFormat: Text.PlainText
            text: strings.t("widget.subtitle")
            color: root.mutedFg
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            width: parent.width
            elide: Text.ElideRight
          }
        }
      }

      // Status + progress card
      BorderSurface {
        width: parent.width
        height: statusInner.implicitHeight + Style.space(20)
        implicitHeight: height
        radius: Style.cornerRadius
        color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.06)
        borderSpec: Border.controlSpec("normal", root.fg, Commons.Color.accent)

        Column {
          id: statusInner
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.top: parent.top
          anchors.margins: Style.space(10)
          spacing: Style.space(6)

          Row {
            width: parent.width
            spacing: Style.space(8)

            Rectangle {
              width: Style.space(8)
              height: Style.space(8)
              radius: Style.space(4)
              anchors.verticalCenter: parent.verticalCenter
              color: root.running ? Commons.Color.accent : (root.errorState ? Commons.Color.urgent : Commons.Color.muted)
            }

            Text {
              textFormat: Text.PlainText
              text: root.headlineText
              color: root.errorState ? Commons.Color.urgent : root.fg
              font.family: Style.font.family
              font.pixelSize: Style.font.body
              font.bold: true
              wrapMode: Text.Wrap
              width: parent.width - Style.space(16)
            }
          }

          Rectangle {
            visible: root.jobKind === "sync" && (root.progressTotal > 0 || root.running) && root.headlineText !== strings.t("result.upToDate")
            width: parent.width
            height: Style.space(4)
            radius: Style.space(2)
            color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.14)
            clip: true

            Rectangle {
              width: root.progressTotal > 0
                ? parent.width * root.progressFraction
                : (root.wifiRestoring ? parent.width * 0.9 : parent.width * 0.25)
              height: parent.height
              radius: parent.radius
              color: Commons.Color.accent
              Behavior on width {
                NumberAnimation { duration: Style.duration(120); easing.type: Easing.OutCubic }
              }
            }
          }
        }
      }

      // Battery / SD card info from last check or sync
      Column {
        visible: root.hasCardInfo
        width: parent.width
        spacing: Style.space(3)

        Text {
          textFormat: Text.PlainText
          width: parent.width
          color: root.fg
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          text: strings.t("storage.battery")
            .arg(root.batteryPct >= 0 ? Commons.I18n.formatNumber(root.batteryPct) : "?")
            .arg(Commons.I18n.formatNumber(root.sdUsedMb, 0))
            .arg(Commons.I18n.formatNumber(root.sdTotalMb, 0))
        }

        Text {
          textFormat: Text.PlainText
          width: parent.width
          color: root.mutedFg
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          text: strings.t("storage.counts")
            .arg(Commons.I18n.formatNumber(root.cardPhotos))
            .arg(Commons.I18n.formatNumber(root.cardVideos))
        }

        Text {
          textFormat: Text.PlainText
          width: parent.width
          color: root.mutedFg
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          text: strings.tn("storage.pending", root.cardPending)
            .arg(Commons.I18n.formatNumber(root.cardPending))
        }
      }

      Text {
        textFormat: Text.PlainText
        width: parent.width
        text: strings.t("wifiNote")
        color: root.mutedFg
        font.family: Style.font.family
        font.pixelSize: Style.font.caption
        wrapMode: Text.Wrap
      }

      PanelSeparator { foreground: root.fg }

      // Action buttons
      Column {
        width: parent.width
        spacing: Style.space(6)

        Row {
          width: parent.width
          spacing: Style.space(8)

          Button {
            width: (parent.width - parent.spacing) / 2
            foreground: root.fg
            text: root.running && root.jobKind === "sync" ? strings.t("action.busy") : strings.t("action.syncNow")
            iconText: "󰓦"
            iconSpinning: root.running && root.jobKind === "sync"
            selected: true
            enabled: !root.running
            opacity: enabled ? 1 : 0.45
            onClicked: root.startSync()
          }

          Button {
            width: (parent.width - parent.spacing) / 2
            foreground: root.fg
            text: root.running && root.jobKind === "inspect" ? strings.t("action.busy") : strings.t("action.check")
            iconText: "󰍉"
            bordered: true
            enabled: !root.running
            opacity: enabled ? 1 : 0.45
            onClicked: root.startInspect()
          }
        }

        Button {
          visible: root.running
          width: parent.width
          foreground: root.fg
          text: strings.t("action.stop")
          iconText: "󰓛"
          bordered: true
          enabled: !root.stopping
          opacity: enabled ? 1 : 0.45
          onClicked: root.stopJob()
        }

        Button {
          width: parent.width
          foreground: root.fg
          text: strings.t("action.openFolder")
          iconText: "󰉋"
          bordered: true
          onClicked: {
            root.openFolder()
            root.close()
          }
        }
      }

      // Recent output (bounded, plain text, no BLE credential chatter)
      Column {
        visible: root.logLines.length > 0
        width: parent.width
        spacing: Style.space(4)

        PanelSectionHeader {
          width: parent.width
          foreground: root.fg
          text: strings.t("log.title")
        }

        BorderSurface {
          width: parent.width
          height: logColumn.implicitHeight + Style.space(14)
          implicitHeight: height
          radius: Style.cornerRadius
          color: Qt.rgba(root.fg.r, root.fg.g, root.fg.b, 0.05)
          borderSpec: Border.controlSpec("normal", root.fg, Commons.Color.accent)

          Column {
            id: logColumn
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.margins: Style.space(7)
            spacing: Style.space(2)

            Repeater {
              model: root.logLines.slice(-4)

              Text {
                required property string modelData
                textFormat: Text.PlainText
                text: Model.plainSafe(modelData, 120)
                width: logColumn.width
                elide: Text.ElideRight
                color: root.mutedFg
                font.family: Style.font.family
                font.pixelSize: Style.font.caption
              }
            }
          }
        }
      }
    }
  }
}
