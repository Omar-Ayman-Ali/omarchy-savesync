import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "../Model.js" as Model

Item {
  id: root

  property var game: null
  property bool focused: false
  property bool busy: false
  property var strings: null
  property var pointerGate: null
  property string statusLabelText: ""

  signal cardActivated()
  signal cardHovered()
  signal syncRequested()
  signal playRequested()
  signal restoreRequested()
  signal cloudToggleRequested(bool enabled)
  signal removeManualRequested()

  property bool confirmingRemove: false

  onFocusedChanged: if (!focused) confirmingRemove = false
  onGameChanged: confirmingRemove = false

  readonly property bool darkTheme: Model.isDarkColor(String(Commons.Color.background))
  readonly property color textPrimary: Model.pickReadableText(String(Commons.Color.background), String(Commons.Color.foreground))
  readonly property color textSecondary: Util.mix(textPrimary, Commons.Color.background, 0.22)
  readonly property color disabledText: Util.mix(textPrimary, Commons.Color.background, 0.36)
  readonly property color accentFg: Model.pickReadableText(String(Commons.Color.accent), "#0e1116")
  readonly property color urgentFg: darkTheme ? "#ffd0d4" : "#7c141c"

  readonly property string statusKey: game ? String(game.statusKey || "blocked") : "blocked"
  readonly property var presentation: Model.statusPresentation(statusKey)
  readonly property bool isConflict: statusKey === "conflict" || statusKey === "deletion_pending"
  readonly property bool isCloud: game ? (game.cloudDetected === true && !game.cloudSyncOverride) : false
  readonly property bool isCloudOverride: game ? (game.cloudDetected === true && game.cloudSyncOverride === true) : false
  readonly property bool isManual: game ? game.isManual === true : false
  readonly property bool canSync: game ? game.canSync === true : false
  readonly property bool canPlay: game ? game.canPlay === true : false
  readonly property int backupCount: game ? Number(game.backupCount || 0) : 0
  readonly property real footerHeight: Style.space(126)

  readonly property string hintText: {
    if (!game) return ""
    var candidate = ""
    if (!canPlay && game.playDisabledReason) candidate = game.playDisabledReason
    else if (!canSync && statusKey !== "synced" && game.syncDisabledReason) candidate = game.syncDisabledReason
    else if (statusKey === "windows_newer" || statusKey === "omarchy_newer") {
      var n = Number(game.changedFilesCount || 0)
      if (n > 0 && root.strings) {
        candidate = root.strings.tn("card.filesChanged", n).arg(Commons.I18n.formatNumber(n))
      }
    }
    var curLabel = statusLabelText || (game ? game.statusLabel : "")
    if (candidate && candidate.toLowerCase() === curLabel.toLowerCase()) return ""
    return candidate
  }

  readonly property bool syncEnabled: !busy && (canSync || isCloud)
  readonly property string syncButtonLabel: {
    if (busy) return "…"
    if (isConflict) return root.strings ? root.strings.t("action.resolve") : "RESOLVE"
    if (isCloud) return root.strings ? root.strings.t("action.enableSync") : "ENABLE"
    return root.strings ? root.strings.t("action.sync") : "SYNC"
  }
  readonly property string playButtonLabel: root.strings ? root.strings.t("action.play") : "PLAY"

  // Smooth focus scale (zero bounce, wrapped in Style.duration)
  scale: root.focused ? 1.025 : 1.0
  z: root.focused ? 10 : 1
  Behavior on scale {
    NumberAnimation {
      duration: Style.duration(140)
      easing.type: Easing.Bezier
      easing.bezierCurve: Style.easeOut
    }
  }

  // Subtle accent focus halo behind card
  Rectangle {
    anchors.fill: parent
    anchors.margins: -Style.space(4)
    radius: Style.cornerRadius + Style.space(4)
    color: Util.alpha(Commons.Color.accent, 0.14)
    border.width: 2
    border.color: Util.alpha(Commons.Color.accent, 0.55)
    opacity: root.focused ? 1 : 0
    Behavior on opacity {
      NumberAnimation {
        duration: Style.duration(140)
        easing.type: Easing.OutCubic
      }
    }
  }

  // Main glass card shell
  Rectangle {
    id: frame
    anchors.fill: parent
    radius: Style.cornerRadius
    clip: true
    color: Util.alpha(Commons.Color.background, 0.46)
    border.width: root.focused ? 2 : 1
    border.color: root.focused ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.20)

    MouseArea {
      anchors.fill: parent
      hoverEnabled: true
      onPositionChanged: function(mouse) {
        if (!root.pointerGate || root.pointerGate.moved(frame, mouse)) {
          root.cardHovered()
        }
      }
      onClicked: {
        root.confirmingRemove = false
        root.cardActivated()
      }
    }

    Column {
      anchors.fill: parent
      spacing: 0

      // Top cover poster fills all space above compact footer (preserves 2:3 Steam capsules)
      CoverArt {
        id: cover
        width: parent.width
        height: Math.max(Style.space(120), parent.height - root.footerHeight)
        title: root.game ? root.game.title : ""
        launcherLabel: root.game ? root.game.displayLauncher : ""
        coverKind: root.game ? root.game.coverKind : "generated"
        coverPath: root.game ? root.game.coverPath : ""
        cloudDetected: root.game ? root.game.cloudDetected === true : false
        cloudSyncOverride: root.isCloudOverride
        cloudLabel: root.strings ? root.strings.t("badge.cloud") : "Cloud"
        cloudOverrideLabel: root.strings ? root.strings.t("badge.cloudOverride") : "Cloud · On"
        cloudTooltip: root.strings
          ? (root.isCloudOverride ? root.strings.t("card.disableCloudTooltip") : root.strings.t("card.enableCloudTooltip"))
          : ""
        cornerRadius: Style.cornerRadius
        onCloudBadgeClicked: {
          if (!root.busy && root.isCloudOverride) {
            root.cloudToggleRequested(false)
          }
        }
      }

      // Theme-aware frosted metadata footer (>= 4.5:1 contrast on dark & light themes)
      Rectangle {
        width: parent.width
        height: parent.height - cover.height
        color: Util.alpha(Commons.Color.background, 0.92)

        Rectangle {
          anchors.top: parent.top
          anchors.left: parent.left
          anchors.right: parent.right
          height: 1
          color: Util.alpha(root.textPrimary, 0.12)
        }

        Column {
          anchors.fill: parent
          anchors.leftMargin: Style.space(10)
          anchors.rightMargin: Style.space(10)
          anchors.topMargin: Style.space(8)
          anchors.bottomMargin: Style.space(8)
          spacing: Style.space(5)

          Item {
            id: titleRow
            width: parent.width
            height: Style.space(20)
            readonly property bool hasGameIcon: root.game !== null && root.game.iconKind === "file" && root.game.iconPath !== ""
            readonly property bool showGameIcon: hasGameIcon && gameIconImg.status === Image.Ready

            Row {
              anchors.fill: parent
              spacing: Style.space(6)

              Rectangle {
                visible: titleRow.showGameIcon
                anchors.verticalCenter: parent.verticalCenter
                width: Style.space(18)
                height: Style.space(18)
                radius: Style.space(4)
                clip: true
                color: Util.alpha(root.textPrimary, 0.08)
                border.width: 1
                border.color: Util.alpha(root.textPrimary, 0.16)

                Image {
                  id: gameIconImg
                  anchors.fill: parent
                  anchors.margins: 1
                  source: titleRow.hasGameIcon ? Util.fileUrl(root.game.iconPath) : ""
                  asynchronous: true
                  cache: true
                  smooth: true
                  mipmap: true
                  fillMode: Image.PreserveAspectFit
                  sourceSize.width: 36
                  sourceSize.height: 36
                }
              }

              PlainText {
                id: titleText
                anchors.verticalCenter: parent.verticalCenter
                width: titleRow.showGameIcon ? (parent.width - Style.space(24)) : parent.width
                text: root.game ? root.game.title : ""
                color: root.textPrimary
                font.pixelSize: Style.font.subtitle
                font.bold: true
                maximumLineCount: 1
                elide: Text.ElideRight
              }
            }

            MouseArea {
              id: titleHover
              anchors.fill: parent
              hoverEnabled: true
              acceptedButtons: Qt.NoButton
            }

            Ui.PanelToolTip {
              visible: titleHover.containsMouse && root.game !== null && (titleText.truncated || root.game.displayLauncher !== "")
              text: {
                if (!root.game) return ""
                if (titleText.truncated && root.game.displayLauncher) {
                  return root.game.title + " · " + root.game.displayLauncher
                }
                return titleText.truncated ? root.game.title : root.game.displayLauncher
              }
            }
          }

          Item {
            width: parent.width
            height: Style.space(24)

            Row {
              anchors.left: parent.left
              anchors.verticalCenter: parent.verticalCenter
              spacing: Style.space(6)

              StatusBadge {
                anchors.verticalCenter: parent.verticalCenter
                glyph: root.presentation.glyph
                label: root.statusLabelText || (root.game ? root.game.statusLabel : "")
                tone: root.presentation.tone
              }

              // Backup restore pill showing count + hover tooltip
              Rectangle {
                visible: root.backupCount > 0
                anchors.verticalCenter: parent.verticalCenter
                height: Style.space(22)
                width: backupPillRow.implicitWidth + Style.space(12)
                radius: height / 2
                color: backupMouse.containsMouse ? Util.alpha(root.textPrimary, 0.18) : Util.alpha(root.textPrimary, 0.08)
                border.width: 1
                border.color: Util.alpha(root.textPrimary, 0.16)

                Row {
                  id: backupPillRow
                  anchors.centerIn: parent
                  spacing: Style.space(3)
                  PlainText {
                    anchors.verticalCenter: parent.verticalCenter
                    text: "\u{F02DA}"
                    color: root.textSecondary
                    font.pixelSize: Style.font.caption + 1
                  }
                  PlainText {
                    anchors.verticalCenter: parent.verticalCenter
                    text: Commons.I18n.formatNumber(root.backupCount)
                    color: root.textSecondary
                    font.pixelSize: Style.font.caption
                    font.bold: true
                  }
                }

                MouseArea {
                  id: backupMouse
                  anchors.fill: parent
                  hoverEnabled: true
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.restoreRequested()
                }

                Ui.PanelToolTip {
                  visible: backupMouse.containsMouse && root.strings !== null
                  text: root.strings
                    ? root.strings.tn("card.backupsTooltip", root.backupCount).arg(Commons.I18n.formatNumber(root.backupCount))
                    : ""
                }
              }
            }

            // Inline remove action for manually added games (2-click confirm)
            Rectangle {
              visible: root.isManual
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              height: Style.space(22)
              width: removeRow.implicitWidth + Style.space(10)
              radius: height / 2
              color: root.confirmingRemove
                ? Util.alpha(Commons.Color.urgent, 0.28)
                : (removeMouse.containsMouse ? Util.alpha(Commons.Color.urgent, 0.18) : Util.alpha(root.textPrimary, 0.08))
              border.width: 1
              border.color: (root.confirmingRemove || removeMouse.containsMouse)
                ? Util.alpha(Commons.Color.urgent, 0.65)
                : Util.alpha(root.textPrimary, 0.16)

              Row {
                id: removeRow
                anchors.centerIn: parent
                spacing: Style.space(3)
                PlainText {
                  anchors.verticalCenter: parent.verticalCenter
                  text: "\u{F01B4}"
                  color: (root.confirmingRemove || removeMouse.containsMouse) ? root.urgentFg : root.textSecondary
                  font.pixelSize: Style.font.caption + 1
                }
                PlainText {
                  visible: root.confirmingRemove
                  anchors.verticalCenter: parent.verticalCenter
                  text: root.strings ? root.strings.t("card.removeManualConfirm") : "Remove?"
                  color: root.urgentFg
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }
              }

              MouseArea {
                id: removeMouse
                anchors.fill: parent
                hoverEnabled: true
                enabled: !root.busy
                cursorShape: root.busy ? Qt.ArrowCursor : Qt.PointingHandCursor
                onClicked: {
                  if (root.confirmingRemove) {
                    root.confirmingRemove = false
                    root.removeManualRequested()
                  } else {
                    root.confirmingRemove = true
                  }
                }
              }

              Ui.PanelToolTip {
                visible: removeMouse.containsMouse && root.strings !== null
                text: root.strings ? root.strings.t("card.removeManualTooltip") : ""
              }
            }
          }

          Item {
            width: parent.width
            height: Style.font.caption + Style.space(4)

            PlainText {
              id: hintLabel
              anchors.fill: parent
              verticalAlignment: Text.AlignVCenter
              text: root.hintText
              color: root.textSecondary
              font.pixelSize: Style.font.caption
              maximumLineCount: 1
              elide: Text.ElideRight
            }

            MouseArea {
              id: hintHover
              anchors.fill: parent
              hoverEnabled: true
              acceptedButtons: Qt.NoButton
            }

            Ui.PanelToolTip {
              visible: hintHover.containsMouse && hintLabel.truncated && root.hintText !== ""
              text: root.hintText
            }
          }

          // Bottom action row: SYNC + PLAY
          Row {
            id: actionRow
            width: parent.width
            spacing: Style.space(6)

            readonly property real halfWidth: Math.floor((width - spacing) / 2)

            Rectangle {
              id: syncBtn
              width: actionRow.halfWidth
              height: Style.space(30)
              radius: Math.max(4, Style.cornerRadius - 2)
              color: {
                if (!root.syncEnabled) return Util.alpha(root.textPrimary, 0.05)
                if (root.isConflict) return syncMouse.containsMouse ? Util.alpha(Commons.Color.urgent, 0.34) : Util.alpha(Commons.Color.urgent, 0.22)
                return syncMouse.containsMouse ? Util.alpha(root.textPrimary, 0.20) : Util.alpha(root.textPrimary, 0.11)
              }
              border.width: 1
              border.color: {
                if (!root.syncEnabled) return Util.alpha(root.textPrimary, 0.10)
                if (root.isConflict) return Util.alpha(Commons.Color.urgent, 0.65)
                return Util.alpha(root.textPrimary, 0.24)
              }

              Row {
                anchors.centerIn: parent
                spacing: Style.space(4)

                PlainText {
                  anchors.verticalCenter: parent.verticalCenter
                  text: root.isConflict ? "\u{F0026}" : "\u{F04E6}"
                  color: root.syncEnabled ? (root.isConflict ? root.urgentFg : root.textPrimary) : root.disabledText
                  font.pixelSize: Style.font.caption + 1
                }

                PlainText {
                  anchors.verticalCenter: parent.verticalCenter
                  text: root.syncButtonLabel
                  color: root.syncEnabled ? (root.isConflict ? root.urgentFg : root.textPrimary) : root.disabledText
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }
              }

              MouseArea {
                id: syncMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: root.syncEnabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: {
                  if (!root.syncEnabled) return
                  if (root.isCloud) root.cloudToggleRequested(true)
                  else root.syncRequested()
                }
              }

              Ui.PanelToolTip {
                visible: syncMouse.containsMouse && !root.syncEnabled && root.game !== null && root.game.syncDisabledReason !== ""
                text: root.game ? root.game.syncDisabledReason : ""
              }
            }

            Rectangle {
              id: playBtn
              width: actionRow.width - actionRow.halfWidth - actionRow.spacing
              height: Style.space(30)
              radius: Math.max(4, Style.cornerRadius - 2)
              color: {
                if (!root.canPlay || root.busy) return Util.alpha(root.textPrimary, 0.05)
                return playMouse.containsMouse ? Qt.lighter(Commons.Color.accent, 1.12) : Commons.Color.accent
              }
              border.width: (root.canPlay && !root.busy) ? 0 : 1
              border.color: Util.alpha(root.textPrimary, 0.10)

              Row {
                anchors.centerIn: parent
                spacing: Style.space(4)

                PlainText {
                  anchors.verticalCenter: parent.verticalCenter
                  text: "\u{F040A}"
                  color: (root.canPlay && !root.busy) ? root.accentFg : root.disabledText
                  font.pixelSize: Style.font.caption + 2
                }

                PlainText {
                  anchors.verticalCenter: parent.verticalCenter
                  text: root.playButtonLabel
                  color: (root.canPlay && !root.busy) ? root.accentFg : root.disabledText
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }
              }

              MouseArea {
                id: playMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: (root.canPlay && !root.busy) ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: {
                  if (root.canPlay && !root.busy) root.playRequested()
                }
              }

              Ui.PanelToolTip {
                visible: playMouse.containsMouse && !root.canPlay && root.game !== null && root.game.playDisabledReason !== ""
                text: root.game ? root.game.playDisabledReason : ""
              }
            }
          }
        }
      }
    }
  }
}
