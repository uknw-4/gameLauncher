// Fenêtre native de gameLauncher : une vraie fenêtre Windows (icône et nom gameLauncher
// dans la barre des tâches) qui affiche l'appli grâce à WebView2, le moteur web intégré à Windows.
package main

import (
	"net/http"
	"os"
	"path/filepath"
	"syscall"
	"time"
	"unsafe"

	webview2 "github.com/jchv/go-webview2"
)

// Repère lu par gamelauncher.py pour savoir que cet exe sait ouvrir sa propre fenêtre.
var windowMarker = "GL_NATIVE_WINDOW_V1"

func serverUp(url string) bool {
	c := &http.Client{Timeout: 800 * time.Millisecond}
	r, err := c.Get(url + "/icon.png")
	if err != nil {
		return false
	}
	r.Body.Close()
	return true
}

// focusExisting remet au premier plan une fenêtre gameLauncher déjà ouverte.
func focusExisting() bool {
	user32 := syscall.NewLazyDLL("user32.dll")
	title, _ := syscall.UTF16PtrFromString("gameLauncher")
	h, _, _ := user32.NewProc("FindWindowW").Call(0, uintptr(unsafe.Pointer(title)))
	if h == 0 {
		return false
	}
	user32.NewProc("ShowWindow").Call(h, 9) // SW_RESTORE
	user32.NewProc("SetForegroundWindow").Call(h)
	return true
}

// runWindow ouvre la fenêtre et rend la main quand on la ferme.
// Code de sortie 3 : WebView2 indisponible (gamelauncher.py se rabat alors sur Edge).
func runWindow(url string) {
	os.Setenv("GAMELAUNCHER_WINDOW", windowMarker)
	if focusExisting() {
		return
	}
	if !serverUp(url) { // lancé depuis un raccourci épinglé : on démarre d'abord le serveur
		startServer([]string{"--no-browser"})
		for i := 0; i < 60 && !serverUp(url); i++ {
			time.Sleep(500 * time.Millisecond)
		}
	}
	data := filepath.Join(os.Getenv("LOCALAPPDATA"), "gameLauncher", "fenetre-native")
	os.MkdirAll(data, 0o755)
	w := webview2.NewWithOptions(webview2.WebViewOptions{
		AutoFocus: true,
		DataPath:  data,
		WindowOptions: webview2.WindowOptions{
			Title: "gameLauncher", Width: 1440, Height: 920, IconId: 1, Center: true,
		},
	})
	if w == nil {
		os.Exit(3)
	}
	defer w.Destroy()
	w.Navigate(url)
	w.Run()
}
