import QtQuick
import qs.Commons
import qs.Commons as Commons
import "../Model.js" as Model

Item {
  id: root

  property bool shown: false
  property var game: null
  property var backups: []
  property bool loading: false
  property bool busy: false
  property bool driveWritable: true
  property var strings: null
  property int selectedIndex: 0
  property string targetSide: "omarchy" // "omarchy" | "windows" | "both"

  signal restoreRequested(string backupId, string target)
  signal cancelled()

  readonly property color textPrimary: Model.pickReadableText(String(Commons.Color.popups.background), String(Commons.Color.popups.text))
  readonly property color textSecondary: Util.mix(textPrimary, Commons.Color.popups.background, 0.20)
  readonly property color textMuted: Util.mix(textPrimary, Commons.Color.popups.background, 0.24)

  readonly property var chosenBackup: Array.isArray(backups) && selectedIndex < backups.length ? backups[selectedIndex] : null
  readonly property string targetSuffix: targetSide === "windows" ? "Windows" : (targetSide === "both" ? "Both" : "Omarchy")

  // Says what gets overwritten. A one-sided restore is carried to the other
  // system by the next sync, so that is said here rather than discovered later.
  readonly property string outcomeText: {
    if (!strings || loading || !chosenBackup) return ""
    var key = "restore.outcome" + targetSuffix
    if (targetSide === "omarchy" && !driveWritable) key = "restore.outcomeOmarchyOffline"
    return strings.t(key).arg(formatDate(chosenBackup.createdAt))
  }

  function clampIndex() {
    var len = Array.isArray(root.backups) ? root.backups.length : 0
    if (len === 0) root.selectedIndex = 0
    else if (root.selectedIndex >= len) root.selectedIndex = len - 1
    else if (root.selectedIndex < 0) root.selectedIndex = 0
  }

  onShownChanged: {
    if (shown) {
      root.selectedIndex = 0
      root.targetSide = "omarchy"
    }
  }
  onGameChanged: {
    root.selectedIndex = 0
    root.targetSide = "omarchy"
  }
  onBackupsChanged: clampIndex()
  onDriveWritableChanged: {
    if (!driveWritable && root.targetSide !== "omarchy") {
      root.targetSide = "omarchy"
    }
  }

  function localizedSide(side) {
    if (!root.strings) return String(side || "")
    var s = String(side || "")
    if (s === "windows") return root.strings.t("restore.sideWindows")
    if (s === "both") return root.strings.t("restore.sideBoth")
    return root.strings.t("restore.sideOmarchy")
  }

  function localizedTrigger(trigger) {
    if (!root.strings) return String(trigger || "")
    var t = String(trigger || "")
    if (t === "login") return root.strings.t("restore.triggerLogin")
    if (t === "game-exit") return root.strings.t("restore.triggerGameExit")
    if (t === "shutdown") return root.strings.t("restore.triggerShutdown")
    return root.strings.t("restore.triggerManual")
  }

  function formatDate(iso) {
    if (!iso) return ""
    var d = new Date(iso)
    if (isNaN(d.getTime())) return String(iso)
    return d.toLocaleString(Qt.locale(Commons.I18n.formatLocale), Locale.ShortFormat)
  }

  function cycleTarget(backwards) {
    var order = root.driveWritable ? ["omarchy", "windows", "both"] : ["omarchy"]
    var idx = order.indexOf(root.targetSide)
    if (idx < 0) idx = 0
    idx = backwards ? (idx + order.length - 1) % order.length : (idx + 1) % order.length
    root.targetSide = order[idx]
  }

  function handleKey(event) {
    if (event.key === Qt.Key_Escape) {
      root.cancelled()
      event.accepted = true
    } else if (event.key === Qt.Key_Up) {
      if (root.selectedIndex > 0) {
        root.selectedIndex--
        backupList.positionViewAtIndex(root.selectedIndex, ListView.Contain)
      }
      event.accepted = true
    } else if (event.key === Qt.Key_Down) {
      if (root.selectedIndex < root.backups.length - 1) {
        root.selectedIndex++
        backupList.positionViewAtIndex(root.selectedIndex, ListView.Contain)
      }
      event.accepted = true
    } else if (event.key === Qt.Key_Tab || event.key === Qt.Key_Backtab) {
      root.cycleTarget(event.key === Qt.Key_Backtab)
      event.accepted = true
    } else if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter) && !root.busy && root.backups.length > 0) {
      var item = root.backups[root.selectedIndex]
      if (item && item.backupId) root.restoreRequested(item.backupId, root.targetSide)
      event.accepted = true
    }
  }

  anchors.fill: parent
  visible: opacity > 0.01
  opacity: shown ? 1 : 0
  Behavior on opacity {
    NumberAnimation { duration: Style.duration(root.shown ? 180 : 120); easing.type: Easing.OutCubic }
  }

  Rectangle {
    anchors.fill: parent
    color: Util.alpha(Commons.Color.background, 0.68)
    MouseArea { anchors.fill: parent; onClicked: root.cancelled() }
  }

  Rectangle {
    anchors.centerIn: parent
    width: Math.min(parent.width - Style.space(48), Style.space(680))
    height: Math.min(parent.height - Style.space(64), Style.space(560))
    radius: Style.cornerRadius
    color: Commons.Color.popups.background
    Accessible.role: Accessible.Dialog
    Accessible.name: dialogTitle.text
    border.width: 1
    border.color: Util.alpha(root.textPrimary, 0.22)
    scale: root.shown ? 1 : 0.97
    Behavior on scale {
      NumberAnimation {
        duration: Style.duration(root.shown ? 180 : 120)
        easing.type: Easing.Bezier
        easing.bezierCurve: Style.easeOut
      }
    }

    MouseArea { anchors.fill: parent }

    Column {
      id: dialogInner
      anchors.fill: parent
      anchors.margins: Style.space(22)
      spacing: Style.space(12)

      Row {
        id: headerRow
        width: parent.width
        spacing: Style.space(10)

        PlainText {
          anchors.verticalCenter: parent.verticalCenter
          text: "\u{F02DA}"
          color: Commons.Color.accent
          font.pixelSize: Style.font.heading
        }

        PlainText {
          id: dialogTitle
          width: parent.width - Style.space(70)
          anchors.verticalCenter: parent.verticalCenter
          text: root.strings
            ? root.strings.t("restore.title").arg(root.game ? root.game.title : "")
            : ""
          color: root.textPrimary
          font.pixelSize: Style.font.heading
          font.bold: true
          elide: Text.ElideRight
          maximumLineCount: 1
        }

        ActionButton {
          width: Style.space(28)
          height: Style.space(28)
          horizontalPadding: 0
          bordered: false
          activeFocusOnTab: false
          iconText: "\u{F0156}"
          tooltipText: root.strings ? root.strings.t("action.close") : ""
          onClicked: root.cancelled()
        }
      }

      // Target OS selector
      Row {
        id: targetRow
        width: parent.width
        spacing: Style.space(8)

        PlainText {
          anchors.verticalCenter: parent.verticalCenter
          text: root.strings ? root.strings.t("restore.target") : ""
          color: root.textSecondary
          font.pixelSize: Style.font.bodySmall
        }

        Repeater {
          model: [
            { id: "omarchy", labelKey: "restore.targetOmarchy", needsWinWrite: false },
            { id: "windows", labelKey: "restore.targetWindows", needsWinWrite: true },
            { id: "both", labelKey: "restore.targetBoth", needsWinWrite: true }
          ]
          delegate: ActionButton {
            required property var modelData
            height: Style.space(28)
            activeFocusOnTab: false
            enabled: !modelData.needsWinWrite || root.driveWritable
            selected: root.targetSide === modelData.id
            ringed: selected
            text: root.strings ? root.strings.t(modelData.labelKey) : modelData.id
            onClicked: root.targetSide = modelData.id
          }
        }
      }

      // Backups list (height computed dynamically so footer never clips)
      Rectangle {
        width: parent.width
        height: Math.max(Style.space(120), dialogInner.height - headerRow.height - targetRow.height - outcome.height - keysHint.height - footerRow.height - Style.space(60))
        radius: Style.cornerRadius
        color: Util.alpha(root.textPrimary, 0.04)
        border.width: 1
        border.color: Util.alpha(root.textPrimary, 0.12)
        clip: true

        PlainText {
          visible: root.loading
          anchors.centerIn: parent
          text: root.strings ? root.strings.t("restore.loading") : ""
          color: root.textSecondary
        }

        PlainText {
          visible: !root.loading && root.backups.length === 0
          anchors.centerIn: parent
          width: parent.width - Style.space(36)
          horizontalAlignment: Text.AlignHCenter
          wrapMode: Text.WordWrap
          text: root.strings ? root.strings.t("restore.empty") : ""
          color: root.textMuted
        }

        ListView {
          id: backupList
          anchors.fill: parent
          anchors.margins: Style.space(8)
          visible: !root.loading && root.backups.length > 0
          model: root.backups
          spacing: Style.space(6)
          currentIndex: root.selectedIndex
          boundsBehavior: Flickable.StopAtBounds

          delegate: Rectangle {
            id: rowItem
            required property int index
            required property var modelData
            readonly property bool selected: root.selectedIndex === index

            width: backupList.width
            height: Style.space(52)
            radius: Style.cornerRadius
            color: selected
              ? Util.alpha(Commons.Color.accent, 0.18)
              : (rowMouse.containsMouse ? Util.alpha(root.textPrimary, 0.10) : Util.alpha(root.textPrimary, 0.05))
            border.width: selected ? Math.max(2, Style.space(2)) : 0
            border.color: Commons.Color.accent

            Column {
              anchors.verticalCenter: parent.verticalCenter
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.margins: Style.space(12)
              spacing: Style.space(2)

              PlainText {
                text: root.formatDate(rowItem.modelData.createdAt)
                  + "  ·  " + root.localizedSide(rowItem.modelData.targetSide)
                  + " (" + root.localizedTrigger(rowItem.modelData.trigger) + ")"
                color: root.textPrimary
                font.pixelSize: Style.font.bodySmall
                font.bold: true
                elide: Text.ElideRight
                width: parent.width
              }

              PlainText {
                text: (root.strings
                  ? root.strings.tn("files.count", rowItem.modelData.totalFiles).arg(Commons.I18n.formatNumber(rowItem.modelData.totalFiles))
                  : (rowItem.modelData.totalFiles + " files")) + "  ·  " + Model.formatBytes(rowItem.modelData.totalBytes)
                color: root.textSecondary
                font.pixelSize: Style.font.caption
              }
            }

            MouseArea {
              id: rowMouse
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.selectedIndex = rowItem.index
            }
          }
        }
      }

      PlainText {
        id: outcome
        width: parent.width
        height: Math.max(implicitHeight, Style.space(32))
        text: root.outcomeText
        color: root.textPrimary
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.WordWrap
        verticalAlignment: Text.AlignVCenter
      }

      Row {
        id: footerRow
        width: parent.width
        spacing: Style.space(10)

        PlainText {
          width: Math.max(Style.space(120), parent.width - cancelBtn.width - restoreBtn.width - Style.space(20))
          anchors.verticalCenter: parent.verticalCenter
          text: root.strings ? root.strings.t("restore.backupNote") : ""
          color: root.textMuted
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
        }

        ActionButton {
          id: cancelBtn
          anchors.verticalCenter: parent.verticalCenter
          height: Style.space(34)
          activeFocusOnTab: false
          text: root.strings ? root.strings.t("action.cancel") : ""
          onClicked: root.cancelled()
        }

        ActionButton {
          id: restoreBtn
          anchors.verticalCenter: parent.verticalCenter
          height: Style.space(34)
          activeFocusOnTab: false
          primary: true
          enabled: !root.busy && root.backups.length > 0
          text: root.strings ? root.strings.t("restore.action" + root.targetSuffix) : ""
          onClicked: {
            var b = root.backups[root.selectedIndex]
            if (b && b.backupId) root.restoreRequested(b.backupId, root.targetSide)
          }
        }
      }

      PlainText {
        id: keysHint
        width: parent.width
        text: root.strings ? root.strings.t("restore.keys") : ""
        color: root.textMuted
        font.pixelSize: Style.font.caption
        horizontalAlignment: Text.AlignRight
        elide: Text.ElideRight
      }
    }
  }
}
