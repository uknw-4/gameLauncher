// gameLauncher.exe : lance gamelauncher.py avec Python, sans fenêtre noire.
// L'appli s'ouvre ensuite dans sa propre fenêtre (mode application d'Edge).
package main

import (
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"unsafe"
)

const createNoWindow = 0x08000000

func messageBox(title, text string, flags uintptr) int {
	user32 := syscall.NewLazyDLL("user32.dll")
	t, _ := syscall.UTF16PtrFromString(title)
	m, _ := syscall.UTF16PtrFromString(text)
	r, _, _ := user32.NewProc("MessageBoxW").Call(0, uintptr(unsafe.Pointer(m)), uintptr(unsafe.Pointer(t)), flags)
	return int(r)
}

func main() {
	exe, _ := os.Executable()
	dir := filepath.Dir(exe)
	script := filepath.Join(dir, "gamelauncher.py")
	if _, err := os.Stat(script); err != nil {
		messageBox("gameLauncher", "gamelauncher.py est introuvable.\n\nGarde gameLauncher.exe dans le même dossier que gamelauncher.py et index.html.", 0x10)
		return
	}
	// pythonw = Python sans console ; on se rabat sur python si besoin
	tries := [][]string{{"pyw", "-3"}, {"pythonw"}, {"py", "-3"}, {"python"}}
	for _, t := range tries {
		path, err := exec.LookPath(t[0])
		if err != nil {
			continue
		}
		args := append(append(t[1:], script), os.Args[1:]...)
		cmd := exec.Command(path, args...)
		cmd.Dir = dir
		cmd.Env = append(os.Environ(), "GAMELAUNCHER_EXE="+exe)
		cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: createNoWindow}
		if err := cmd.Start(); err == nil {
			return // gameLauncher tourne maintenant tout seul
		}
	}
	if messageBox("gameLauncher", "Python est introuvable sur ce PC.\n\nInstalle Python 3 depuis python.org en cochant « Add python.exe to PATH », puis relance gameLauncher.\n\nOuvrir la page de téléchargement ?", 0x34) == 6 {
		exec.Command("rundll32", "url.dll,FileProtocolHandler", "https://www.python.org/downloads/").Start()
	}
}
