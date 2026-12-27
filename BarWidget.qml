import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "Model.js" as Model
import "components"

Ui.BarWidget {
  id: root
  moduleName: "arslan.savesync"

  readonly property var service: root.bar && root.bar.shell && typeof root.bar.shell.serviceFor === "function"
    ? root.bar.shell.serviceFor(root.moduleName)
    : null

  // Optional preview properties for `omarchy agent look plugin --set ...`
  property string previewStatus: ""
  property int previewCount: -1

  property bool popupOpen: false

  function close() {
    popupOpen = false
  }

  readonly property int displayCount: previewCount >= 0
    ? previewCount
    : (service ? service.badgeCount : 0)
  readonly property bool isDriveError: service ? service.driveHasError : false
  readonly property bool isDriveWritable: service ? service.driveWritable : false
  readonly property bool isConflict: previewStatus === "conflict"
    || (service ? (service.conflictCount > 0 || service.driveHasError) : false)
  readonly property bool isPending: previewStatus === "needs_sync"
    || (service ? service.needsSyncCount > 0 : false)
  readonly property bool canSyncNow: service !== null && !service.busy && isDriveWritable && !isDriveError
  readonly property bool showRebootButton: service !== null && service.rebootToWindowsAvailable
  readonly property var driveInfo: service ? service.drive : Model.defaultDrive()
  readonly property var drivePres: Model.drivePresentation(driveInfo)
  readonly property string barLabel: displayCount > 0
    ? ("\u{F02B4} " + Commons.I18n.formatNumber(displayCount))
    : "\u{F02B4}"
  readonly property string safeTooltip: {
    var raw
    if (isConflict && displayCount > 0) {
      raw = strings.t("bar.tooltipConflict").arg(Commons.I18n.formatNumber(displayCount))
    } else if (isDriveError) {
      raw = strings.t("bar.tooltipDriveError").arg(strings.t(drivePres.key))
    } else if (isPending && displayCount > 0) {
      raw = strings.t("bar.tooltipPending").arg(Commons.I18n.formatNumber(displayCount))
    } else {
      raw = strings.t("bar.tooltipIdle").arg(strings.t(drivePres.key))
    }
    return Model.neutralizeMarkup(raw, 120)
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  Ui.WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.barLabel
    active: root.isConflict
    centerFigures: false
    tooltipText: root.safeTooltip
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) {
        root.popupOpen = !root.popupOpen
      } else {
        root.popupOpen = false
        if (root.bar && root.bar.shell && typeof root.bar.shell.toggle === "function") {
          root.bar.shell.toggle(root.moduleName, "{}")
        }
      }
    }
  }

  Ui.KeyboardPanel {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    focusTarget: keys
    contentWidth: popup.fittedContentWidth(Style.space(300))
    contentHeight: popup.fittedContentHeight(popCol.implicitHeight)

    Item {
      id: keys
      anchors.fill: parent

      function step(forward) {
        var next = (keys.Window.activeFocusItem || keys).nextItemInFocusChain(forward)
        if (next) next.forceActiveFocus()
      }

      Keys.onEscapePressed: root.close()
      Keys.onTabPressed: step(true)
      Keys.onBacktabPressed: step(false)
      Keys.onDownPressed: step(true)
      Keys.onUpPressed: step(false)

      Column {
        id: popCol
        width: parent.width
        spacing: Style.space(10)

        PanelHeader {
          width: parent.width
          glyph: "\u{F02B4}"
          title: strings.t("app.title")
          subtitle: {
            if (root.isDriveError || !root.isDriveWritable) {
              return strings.t("bar.driveUnavailable").arg(strings.t(root.drivePres.key))
            }
            if (root.displayCount === 0) return strings.t("bar.allSynced")
            if (root.service && root.service.conflictCount > 0) {
              return strings.tn("conflicts.count", root.service.conflictCount).arg(Commons.I18n.formatNumber(root.service.conflictCount))
            }
            return strings.tn("pending.count", root.displayCount).arg(Commons.I18n.formatNumber(root.displayCount))
          }
          subtitleColor: root.isDriveError || root.isConflict
            ? Util.mix(Commons.Color.urgent, Commons.Color.popups.text, 0.45)
            : Commons.Color.popups.text
        }

        PlainText {
          width: parent.width
          text: root.drivePres.glyph + "  " + strings.t(root.drivePres.key)
          color: Commons.Color.popups.text
          font.pixelSize: Style.font.bodySmall
          elide: Text.ElideRight
        }

        PlainText {
          width: parent.width
          text: {
            var ts = root.service && root.service.summary ? root.service.summary.lastAutoSyncAt : ""
            var formatted = strings.t("bar.never")
            if (ts) {
              var d = new Date(ts)
              if (!isNaN(d.getTime())) {
                formatted = d.toLocaleString(Qt.locale(Commons.I18n.formatLocale), Locale.ShortFormat)
              }
            }
            return strings.t("bar.lastSync").arg(formatted)
          }
          color: Util.mix(Commons.Color.popups.text, Commons.Color.popups.background, 0.12)
          font.pixelSize: Style.font.caption
          elide: Text.ElideRight
        }

        Row {
          width: parent.width
          spacing: Style.space(6)

          ActionButton {
            width: Math.floor((parent.width - parent.spacing) / 2)
            text: strings.t("header.syncAll")
            primary: root.canSyncNow && root.isPending && !root.isConflict
            enabled: root.canSyncNow
            onClicked: {
              if (root.service) root.service.syncAll()
              root.popupOpen = false
            }
          }

          ActionButton {
            width: parent.width - Math.floor((parent.width - parent.spacing) / 2) - parent.spacing
            text: strings.t("bar.openLibrary")
            primary: root.isConflict && !root.isDriveError
            onClicked: {
              root.popupOpen = false
              if (root.bar && root.bar.shell && typeof root.bar.shell.toggle === "function") {
                root.bar.shell.toggle(root.moduleName, "{}")
              }
            }
          }
        }

        ActionButton {
          visible: root.showRebootButton
          width: parent.width
          text: strings.t("bar.rebootWin")
          enabled: root.canSyncNow
          onClicked: {
            root.popupOpen = false
            if (root.bar && root.bar.shell && typeof root.bar.shell.toggle === "function") {
              root.bar.shell.toggle(root.moduleName, JSON.stringify({ confirmReboot: true }))
            }
          }
        }
      }
    }
  }
}
