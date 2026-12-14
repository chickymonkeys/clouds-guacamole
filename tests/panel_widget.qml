import QtQuick
import Quickshell
import qs.Commons as Commons
import "gui" as G

// The production bar widget off-screen, on a stand-in bar whose shell offers the plugin's
// shared service: the widget must use it, start no connection of its own, and build its panel
// only when asked.
ShellRoot {
  id: root
  property int step: 0
  property var widget: null
  property var other: null
  property var checks: [
    function() {
      var component = Qt.createComponent(Qt.resolvedUrl("gui/Panel.qml"))
      truth(component.status === Component.Ready, component.errorString())
      root.widget = component.createObject(host, { bar: fakeBar })
      truth(root.widget !== null, "widget created")
    },
    function() {
      truth(root.widget.service === shared, "uses the plugin's shared service")
      equal(find(root.widget, function(item) { return typeof item.connectNow === "function" && item.pluginDir !== "" }), null,
            "its own connection stays idle")
      equal(root.widget.panelView(), null, "no panel built before it opens")
      shared._applyState({ summary: { drives: 1, streaming: 0, mounted: 0, folders: 3, syncing: 1, waitingNetwork: 0,
                                      localChanges: 0, attention: 0, uploads: 0 } })
    },
    function() {
      truth(shared.busy && !shared.moving, "a sync that only checks")
      var icon = find(root.widget, function(item) { return typeof item.attention === "boolean" && typeof item.offline === "boolean" })
      truth(icon !== null, "bar icon found")
      truth(!icon.busy, "the bar icon stays still while nothing is copied")
      shared._applyState({ transfers: { count: 2, speed: 1000, names: ["a", "b"] } })
    },
    function() {
      var icon = find(root.widget, function(item) { return typeof item.attention === "boolean" && typeof item.offline === "boolean" })
      truth(icon.busy, "and spins once files move")
      root.widget.openView("settings")
    },
    function() {
      truth(root.widget.panelView() !== null, "the panel is built when it opens")
      equal(root.widget.panelView().currentView, "settings", "on the view asked for")
      truth(root.widget.panelView().service === shared, "with the shared service")
      // A second screen's widget, on the same connection
      root.other = Qt.createComponent(Qt.resolvedUrl("gui/Panel.qml")).createObject(host, { bar: fakeBar })
      shared._applyState({ drives: [{ name: "Cloud", label: "Cloud", stream: false, mountState: "off",
                                      folders: [{ id: "a", remote: "Cloud", name: "Notes", path: "Notes",
                                                  local: "/tmp/notes", state: "synced", initialized: true }] }] })
      root.widget.openView("drives")
      root.other.openView("drives")
    },
    function() {
      var edit = find(root.widget.panelView(), function(item) { return item.text === "Edit global list" })
      truth(edit !== null, "a folder's link to the global never-sync list, on the first screen")
      edit.clicked()
    },
    function() {
      equal(root.widget.panelView().currentView, "settings", "the folder's panel shows the never-sync list")
      equal(root.other.panelView().currentView, "drives", "the other screen's panel stays where it was")
      console.log("PANEL_WIDGET_PASS")
      Qt.quit()
    },
  ]

  function truth(value, message) { if (!value) throw new Error(message || "expected true") }
  function equal(actual, expected, message) {
    if (actual !== expected) throw new Error((message ? message + ": " : "") + actual + " !== " + expected)
  }
  function find(item, predicate) {
    if (!item) return null
    if (predicate(item)) return item
    var kids = item.children || []
    for (var i = 0; i < kids.length; i++) {
      var found = find(kids[i], predicate)
      if (found) return found
    }
    return null
  }

  G.Service { id: shared; connected: true }

  QtObject {
    id: fakeBar
    property color foreground: "white"
    property color urgent: "red"
    property string fontFamily: "sans"
    property var shell: QtObject {
      function serviceFor(id) { return id === "chickymonkeys.guacamole" ? shared : null }
    }
  }

  FloatingWindow {
    implicitWidth: 300
    implicitHeight: 60
    Item { id: host; anchors.fill: parent }
  }

  Timer {
    interval: 250
    running: true
    repeat: true
    onTriggered: {
      try {
        root.checks[root.step++]()
      } catch (error) {
        console.error("PANEL_WIDGET_FAIL step " + root.step + ": " + error)
        Qt.quit()
      }
    }
  }
}
