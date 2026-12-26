import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "../Model.js" as Model

Item {
  id: root

  property string title: ""
  property string launcherLabel: ""
  property string coverKind: "generated"
  property string coverPath: ""
  property bool cloudDetected: false
  property bool cloudSyncOverride: false
  property string cloudLabel: "Cloud"
  property string cloudOverrideLabel: "Cloud · On"
  property string cloudTooltip: ""
  property int cornerRadius: Style.cornerRadius

  signal cloudBadgeClicked()

  readonly property real hue: Model.tileHue(title)
  readonly property string initials: Model.titleInitials(title)
  readonly property bool hasPosterSource: coverKind === "file" && coverPath !== ""
  readonly property bool showPoster: hasPosterSource && poster.status === Image.Ready
  readonly property bool isLandscapePoster: showPoster && poster.implicitHeight > 0
    && (poster.implicitWidth / poster.implicitHeight) > 1.15
  readonly property bool hasCenterIconSource: coverKind === "icon" && coverPath !== ""
  readonly property bool showCenterIcon: hasCenterIconSource && centerIcon.status === Image.Ready
  readonly property color accentFg: Model.pickReadableText(String(Commons.Color.accent), "#0e1116")

  clip: true

  // Deterministic poster gradient backdrop (also serves as ambient base behind landscape headers)
  Rectangle {
    anchors.fill: parent
    visible: !root.showPoster || root.isLandscapePoster
    gradient: Gradient {
      GradientStop { position: 0.0; color: Qt.hsla(root.hue, 0.34, 0.24, 1.0) }
      GradientStop { position: 0.55; color: Qt.hsla((root.hue + 0.07) % 1.0, 0.30, 0.14, 1.0) }
      GradientStop { position: 1.0; color: Qt.hsla((root.hue + 0.12) % 1.0, 0.24, 0.08, 1.0) }
    }

    // Subtle geometric sheen bars for generated/icon tiles
    Rectangle {
      visible: !root.showPoster
      x: parent.width * -0.15
      y: parent.height * 0.08
      width: parent.width * 1.4
      height: Style.space(2)
      rotation: -28
      color: Util.alpha(Commons.Color.accent, 0.28)
    }

    Rectangle {
      visible: !root.showPoster
      x: parent.width * -0.15
      y: parent.height * 0.14
      width: parent.width * 1.4
      height: 1
      rotation: -28
      color: Util.alpha("#ffffff", 0.10)
    }

    // Centered monogram or extracted .exe game icon (only when no poster exists)
    Rectangle {
      visible: !root.showPoster
      anchors.centerIn: parent
      anchors.verticalCenterOffset: root.launcherLabel !== "" ? -Style.space(10) : 0
      width: Math.min(parent.width * 0.46, Style.space(96))
      height: width
      radius: Style.space(16)
      clip: true
      color: Util.alpha("#000000", 0.28)
      border.width: 1
      border.color: Util.alpha("#ffffff", 0.20)

      Image {
        id: centerIcon
        anchors.fill: parent
        anchors.margins: Style.space(8)
        visible: root.showCenterIcon
        source: root.hasCenterIconSource ? Util.fileUrl(root.coverPath) : ""
        asynchronous: true
        cache: true
        smooth: true
        mipmap: true
        fillMode: Image.PreserveAspectFit
        sourceSize.width: 192
        sourceSize.height: 192
      }

      PlainText {
        visible: !root.showCenterIcon
        anchors.centerIn: parent
        text: root.initials
        color: Util.alpha("#ffffff", 0.92)
        font.pixelSize: Math.max(Style.font.display, Math.round(parent.width * 0.38))
        font.bold: true
      }
    }

    // Subtle launcher badge on generated tiles instead of duplicating the full game title
    PlainText {
      visible: !root.showPoster && root.launcherLabel !== ""
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.bottom: parent.bottom
      anchors.margins: Style.space(12)
      anchors.bottomMargin: Style.space(14)
      text: root.launcherLabel
      color: Util.alpha("#f2f5f8", 0.78)
      font.pixelSize: Style.font.caption
      horizontalAlignment: Text.AlignHCenter
      elide: Text.ElideRight
      maximumLineCount: 1
    }
  }

  // Dimmed ambient fill for landscape header art (e.g. 460x215 Steam headers)
  Image {
    anchors.fill: parent
    visible: root.isLandscapePoster
    source: root.isLandscapePoster ? poster.source : ""
    asynchronous: true
    cache: true
    smooth: true
    fillMode: Image.PreserveAspectCrop
    opacity: 0.22
    sourceSize.width: 240
    sourceSize.height: 360
  }

  // Primary cover poster: portrait/square crops centered; wide landscape headers fit cleanly without edge loss
  Image {
    id: poster
    anchors.fill: parent
    anchors.margins: root.isLandscapePoster ? Style.space(6) : 0
    visible: root.showPoster
    source: root.hasPosterSource ? Util.fileUrl(root.coverPath) : ""
    asynchronous: true
    cache: true
    smooth: true
    mipmap: true
    fillMode: root.isLandscapePoster ? Image.PreserveAspectFit : Image.PreserveAspectCrop
    verticalAlignment: Image.AlignVCenter
    horizontalAlignment: Image.AlignHCenter
    sourceSize.width: Math.max(240, Math.round(root.width * 1.5))
    sourceSize.height: Math.max(360, Math.round(root.height * 1.5))
  }

  // Soft bottom feather gradient blending poster into card footer
  Rectangle {
    anchors.left: parent.left
    anchors.right: parent.right
    anchors.bottom: parent.bottom
    height: Math.max(Style.space(36), parent.height * 0.20)
    gradient: Gradient {
      GradientStop { position: 0.0; color: "transparent" }
      GradientStop { position: 1.0; color: Util.alpha(Commons.Color.background, 0.76) }
    }
  }

  // Optional corner Steam Cloud badge (clickable when override is active to turn override back off)
  Rectangle {
    id: cloudBadge
    visible: root.cloudDetected
    anchors.top: parent.top
    anchors.right: parent.right
    anchors.margins: Style.space(8)
    height: Style.space(22)
    width: cloudRow.implicitWidth + Style.space(12)
    radius: height / 2
    color: root.cloudSyncOverride
      ? (cloudMouse.containsMouse ? Qt.lighter(Commons.Color.accent, 1.1) : Commons.Color.accent)
      : Util.alpha("#0e1116", 0.80)
    border.width: 1
    border.color: root.cloudSyncOverride ? Util.alpha(root.accentFg, 0.25) : Util.alpha("#ffffff", 0.24)

    Row {
      id: cloudRow
      anchors.centerIn: parent
      spacing: Style.space(4)

      PlainText {
        anchors.verticalCenter: parent.verticalCenter
        text: "\u{F015F}"
        color: root.cloudSyncOverride ? root.accentFg : "#eef2f6"
        font.pixelSize: Style.font.caption + 1
      }

      PlainText {
        anchors.verticalCenter: parent.verticalCenter
        text: root.cloudSyncOverride ? root.cloudOverrideLabel : root.cloudLabel
        color: root.cloudSyncOverride ? root.accentFg : "#eef2f6"
        font.pixelSize: Style.font.caption
        font.bold: true
      }
    }

    MouseArea {
      id: cloudMouse
      anchors.fill: parent
      hoverEnabled: true
      cursorShape: root.cloudSyncOverride ? Qt.PointingHandCursor : Qt.ArrowCursor
      onClicked: {
        if (root.cloudSyncOverride) root.cloudBadgeClicked()
      }
    }

    Ui.PanelToolTip {
      visible: cloudMouse.containsMouse && root.cloudTooltip !== ""
      text: root.cloudTooltip
    }
  }
}
