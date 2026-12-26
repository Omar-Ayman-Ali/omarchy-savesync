import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "../Model.js" as Model

Item {
  id: root

  property bool shown: false
  property var game: null
  property var strings: null
  property int selectedSideIndex: 0 // 0 = windows, 1 = omarchy
  property bool busy: false
  property bool driveWritable: true

  signal resolveRequested(string side)
  signal cancelled()

  readonly property var conflictObj: game && game.conflict ? game.conflict : null
  readonly property var winSide: conflictObj && conflictObj.windows ? conflictObj.windows : null
  readonly property var linSide: conflictObj && conflictObj.omarchy ? conflictObj.omarchy : null
  readonly property bool isDeletionPending: (game && game.statusKey === "deletion_pending")
    || (conflictObj && conflictObj.kind === "deletion_pending")

  readonly property bool darkTheme: Model.isDarkColor(String(Commons.Color.popups.background))
  readonly property color textPrimary: Model.pickReadableText(String(Commons.Color.popups.background), String(Commons.Color.popups.text))
  readonly property color textSecondary: Util.mix(textPrimary, Commons.Color.popups.background, 0.20)
  readonly property color textMuted: Util.mix(textPrimary, Commons.Color.popups.background, 0.34)
  readonly property color accentFg: Model.pickReadableText(String(Commons.Color.accent), "#0e1116")
  readonly property color urgentFg: darkTheme ? "#f8b8bd" : "#8c1820"
  readonly property color warnFg: darkTheme ? "#f5dc9f" : "#6e4700"

  function syncDefaultSide() {
    root.selectedSideIndex = Model.preferredConflictSide(root.conflictObj, root.driveWritable)
  }

  onShownChanged: if (shown) syncDefaultSide()
  onGameChanged: if (shown) syncDefaultSide()
  onDriveWritableChanged: if (!driveWritable && selectedSideIndex === 1) selectedSideIndex = 0

  function formatDate(iso) {
    if (!iso) return strings ? strings.t("conflict.unknownDate") : "Unknown"
    var d = new Date(iso)
    if (isNaN(d.getTime())) return String(iso)
    return d.toLocaleString(Qt.locale(Commons.I18n.formatLocale), Locale.ShortFormat)
  }

  function handleKey(event) {
    if (event.key === Qt.Key_Escape) {
      root.cancelled()
      event.accepted = true
      return
    }
    var dir = Util.readingKey(event)
    if (dir === Qt.Key_Left) {
      root.selectedSideIndex = 0
      event.accepted = true
    } else if (dir === Qt.Key_Right) {
      if (root.driveWritable) root.selectedSideIndex = 1
      event.accepted = true
    } else if (event.key === Qt.Key_Tab || event.key === Qt.Key_Backtab) {
      if (root.driveWritable) {
        root.selectedSideIndex = root.selectedSideIndex === 0 ? 1 : 0
      } else {
        root.selectedSideIndex = 0
      }
      event.accepted = true
    } else if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter) && !root.busy) {
      if (root.selectedSideIndex === 1 && !root.driveWritable) {
        event.accepted = true
        return
      }
      root.resolveRequested(root.selectedSideIndex === 0 ? "windows" : "omarchy")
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
    id: dialog
    anchors.centerIn: parent
    width: Math.min(parent.width - Style.space(48), Style.space(860))
    height: Math.min(parent.height - Style.space(64), contentCol.implicitHeight + Style.space(48))
    radius: Style.cornerRadius + 2
    color: Util.alpha(Commons.Color.popups.background, 0.96)
    border.width: 1
    border.color: Util.alpha(root.textPrimary, 0.22)
    clip: true
    scale: root.shown ? 1 : 0.97
    Behavior on scale {
      NumberAnimation {
        duration: Style.duration(root.shown ? 180 : 120)
        easing.type: Easing.Bezier
        easing.bezierCurve: Style.easeOut
      }
    }

    MouseArea { anchors.fill: parent } // Absorb clicks inside dialog

    Flickable {
      id: modalScroll
      anchors.fill: parent
      anchors.margins: Style.space(24)
      contentWidth: width
      contentHeight: contentCol.implicitHeight
      boundsBehavior: Flickable.StopAtBounds
      clip: true

      Column {
        id: contentCol
        width: modalScroll.width
        spacing: Style.space(14)

        Row {
          width: parent.width
          spacing: Style.space(10)

          PlainText {
            anchors.verticalCenter: parent.verticalCenter
            text: "\u{F0026}"
            color: root.urgentFg
            font.pixelSize: Style.font.heading
          }

          PlainText {
            width: parent.width - Style.space(70)
            anchors.verticalCenter: parent.verticalCenter
            text: {
              var gTitle = root.game ? root.game.title : ""
              if (!root.strings) return gTitle
              return root.isDeletionPending
                ? root.strings.t("conflict.deletionTitle").arg(gTitle)
                : root.strings.t("conflict.title").arg(gTitle)
            }
            color: root.textPrimary
            font.pixelSize: Style.font.heading
            font.bold: true
            elide: Text.ElideRight
            maximumLineCount: 1
          }

          Rectangle {
            anchors.verticalCenter: parent.verticalCenter
            width: Style.space(28)
            height: Style.space(28)
            radius: Style.space(6)
            color: closeMouse.containsMouse ? Util.alpha(root.textPrimary, 0.16) : "transparent"

            PlainText {
              anchors.centerIn: parent
              text: "\u{F0156}"
              color: root.textSecondary
              font.pixelSize: Style.font.subtitle
            }
            MouseArea {
              id: closeMouse
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.cancelled()
            }
            Ui.PanelToolTip {
              visible: closeMouse.containsMouse && root.strings !== null
              text: root.strings ? root.strings.t("action.close") : ""
            }
          }
        }

        PlainText {
          width: parent.width
          visible: text !== ""
          text: root.conflictObj ? root.conflictObj.reasonText : ""
          color: root.textPrimary
          font.pixelSize: Style.font.body
          wrapMode: Text.WordWrap
        }

        // Deletion safety callout (when deletion_pending) or dual-boot clock warning
        Rectangle {
          width: parent.width
          height: warnText.implicitHeight + Style.space(14)
          radius: Style.cornerRadius
          color: Util.alpha(root.isDeletionPending ? Commons.Color.urgent : Commons.Color.warning, 0.14)
          border.width: 1
          border.color: Util.alpha(root.isDeletionPending ? Commons.Color.urgent : Commons.Color.warning, 0.45)

          PlainText {
            id: warnText
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            anchors.margins: Style.space(12)
            text: {
              if (!root.strings) return ""
              var msg = root.isDeletionPending
                ? root.strings.t("conflict.deletionHint")
                : root.strings.t("conflict.clockWarning")
              if (!root.driveWritable) {
                msg += "  " + root.strings.t("conflict.windowsReadOnly")
              }
              return "\u{F0026}  " + msg
            }
            color: root.isDeletionPending ? root.urgentFg : root.warnFg
            font.pixelSize: Style.font.bodySmall
            wrapMode: Text.WordWrap
          }
        }

        // Side-by-side Windows vs Omarchy comparison
        Row {
          id: sideRow
          width: parent.width
          spacing: Style.space(14)
          readonly property real colWidth: Math.floor((width - spacing) / 2)

          Repeater {
            model: [
              { idx: 0, side: "windows", glyph: "\u{F05B3}", titleKey: "conflict.windows", btnKey: "conflict.keepWindows" },
              { idx: 1, side: "omarchy", glyph: "\u{F02B4}", titleKey: "conflict.omarchy", btnKey: "conflict.keepOmarchy" }
            ]

            delegate: Rectangle {
              id: sideCard
              required property var modelData
              readonly property bool isOmarchySide: modelData.idx === 1
              readonly property bool sideEnabled: !root.busy && (!isOmarchySide || root.driveWritable)
              readonly property bool selected: root.selectedSideIndex === modelData.idx && sideEnabled
              readonly property var info: modelData.idx === 0 ? root.winSide : root.linSide
              readonly property int fileCount: info ? Number(info.fileCount || 0) : 0
              readonly property int totalBytes: info ? Number(info.totalBytes || 0) : 0
              readonly property var changedFiles: (info && info.changedFiles && info.changedFiles.length > 0) ? info.changedFiles : []

              width: sideRow.colWidth
              height: Math.max(Style.space(220), sideCol.implicitHeight + Style.space(28))
              radius: Style.cornerRadius
              color: selected ? Util.alpha(Commons.Color.accent, 0.12) : Util.alpha(root.textPrimary, 0.05)
              border.width: selected ? 2 : 1
              border.color: selected ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.18)
              opacity: sideEnabled ? 1.0 : 0.58

              MouseArea {
                anchors.fill: parent
                enabled: sideCard.sideEnabled
                onClicked: root.selectedSideIndex = sideCard.modelData.idx
              }

              Column {
                id: sideCol
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.margins: Style.space(14)
                spacing: Style.space(8)

                Row {
                  spacing: Style.space(8)
                  PlainText {
                    anchors.verticalCenter: parent.verticalCenter
                    text: sideCard.modelData.glyph
                    color: sideCard.selected ? Commons.Color.accent : root.textPrimary
                    font.pixelSize: Style.font.title
                  }
                  PlainText {
                    anchors.verticalCenter: parent.verticalCenter
                    text: root.strings ? root.strings.t(sideCard.modelData.titleKey) : sideCard.modelData.side
                    color: root.textPrimary
                    font.pixelSize: Style.font.title
                    font.bold: true
                  }
                }

                PlainText {
                  width: parent.width
                  text: (root.strings
                    ? root.strings.tn("files.count", sideCard.fileCount).arg(Commons.I18n.formatNumber(sideCard.fileCount))
                    : (sideCard.fileCount + " files")) + "  ·  " + Model.formatBytes(sideCard.totalBytes)
                  color: root.textSecondary
                  font.pixelSize: Style.font.bodySmall
                }

                PlainText {
                  width: parent.width
                  text: root.strings
                    ? root.strings.t("conflict.latestDate").arg(root.formatDate(sideCard.info ? sideCard.info.latestMtime : ""))
                    : root.formatDate(sideCard.info ? sideCard.info.latestMtime : "")
                  color: root.textMuted
                  font.pixelSize: Style.font.caption
                  elide: Text.ElideRight
                }

                Rectangle { width: parent.width; height: 1; color: Util.alpha(root.textPrimary, 0.12) }

                Repeater {
                  model: sideCard.changedFiles.slice(0, 5)
                  delegate: Row {
                    required property var modelData
                    width: sideCol.width
                    spacing: Style.space(6)
                    PlainText {
                      width: parent.width - Style.space(76)
                      text: modelData.relPath
                      color: root.textPrimary
                      font.pixelSize: Style.font.caption
                      elide: Text.ElideMiddle
                    }
                    PlainText {
                      width: Style.space(70)
                      horizontalAlignment: Text.AlignRight
                      text: String(modelData.fileState || "").indexOf("deleted") !== -1
                        ? (root.strings ? root.strings.t("conflict.deletedTag") : "deleted")
                        : Model.formatBytes(modelData.bytes)
                      color: String(modelData.fileState || "").indexOf("deleted") !== -1 ? root.urgentFg : root.textMuted
                      font.pixelSize: Style.font.caption
                    }
                  }
                }

                PlainText {
                  visible: sideCard.changedFiles.length === 0
                  text: root.strings ? root.strings.t("conflict.noChangedFiles") : ""
                  color: root.textMuted
                  font.pixelSize: Style.font.caption
                }

                Item { width: 1; height: Style.space(6) }

                Rectangle {
                  width: parent.width
                  height: Style.space(34)
                  radius: Math.max(4, Style.cornerRadius - 2)
                  color: {
                    if (!sideCard.sideEnabled) return Util.alpha(root.textPrimary, 0.06)
                    if (sideCard.selected) return sideBtnMouse.containsMouse ? Qt.lighter(Commons.Color.accent, 1.12) : Commons.Color.accent
                    return sideBtnMouse.containsMouse ? Util.alpha(root.textPrimary, 0.20) : Util.alpha(root.textPrimary, 0.12)
                  }
                  border.width: sideCard.selected ? 0 : 1
                  border.color: Util.alpha(root.textPrimary, 0.24)

                  PlainText {
                    anchors.centerIn: parent
                    text: root.strings ? root.strings.t(sideCard.modelData.btnKey) : sideCard.modelData.side
                    color: sideCard.selected ? root.accentFg : (sideCard.sideEnabled ? root.textPrimary : root.textMuted)
                    font.pixelSize: Style.font.body
                    font.bold: true
                  }

                  MouseArea {
                    id: sideBtnMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    enabled: sideCard.sideEnabled
                    cursorShape: sideCard.sideEnabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                    onClicked: root.resolveRequested(sideCard.modelData.side)
                  }

                  Ui.PanelToolTip {
                    visible: sideBtnMouse.containsMouse && !sideCard.sideEnabled && sideCard.isOmarchySide && root.strings !== null
                    text: root.strings ? root.strings.t("conflict.windowsReadOnly") : ""
                  }
                }
              }
            }
          }
        }

        PlainText {
          width: parent.width
          text: root.strings ? root.strings.t("conflict.backupNote") : ""
          color: root.textMuted
          font.pixelSize: Style.font.caption
          horizontalAlignment: Text.AlignHCenter
          wrapMode: Text.WordWrap
        }
      }
    }
  }
}
