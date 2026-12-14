import QtQuick
import qs.Commons
import qs.Commons as Commons

// The sync glyph, turning while `spinning`: twelve steps a turn, one every 90 ms. A smooth turn
// redraws its window at the screen's refresh rate, and for the bar's icon that is every bar on
// every screen; it kept the shell at half a core for as long as anything synced. Still when
// the user has turned animations off.
Text {
  id: root

  property bool spinning: false

  text: "󰑐"
  textFormat: Text.PlainText
  color: Commons.Color.accent
  transformOrigin: Item.Center

  Timer {
    interval: 90
    repeat: true
    running: root.spinning && !Style.reduceMotion
    onTriggered: root.rotation = (root.rotation + 30) % 360
    onRunningChanged: if (!running) root.rotation = 0
  }
}
