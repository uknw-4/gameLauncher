// gameLauncher.exe : lance gamelauncher.py avec Python, sans fenêtre noire.
// Si l'appli n'est pas à côté de l'exe, il la télécharge depuis GitHub et l'installe
// dans %LOCALAPPDATA%\Programs\gameLauncher (tes données y restent ensuite).
package main

import (
	"archive/zip"
	"bytes"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

const (
	createNoWindow = 0x08000000
	releaseZip     = "https://github.com/uknw-4/gameLauncher/releases/latest/download/gameLauncher.zip"
)

var appFiles = map[string]bool{"gamelauncher.py": true, "index.html": true, "LISEZMOI.txt": true,
	"gamelauncher.ico": true, "icon.png": true, "VERSION": true, "gameLauncher.exe": true}

func messageBox(title, text string, flags uintptr) int {
	user32 := syscall.NewLazyDLL("user32.dll")
	t, _ := syscall.UTF16PtrFromString(title)
	m, _ := syscall.UTF16PtrFromString(text)
	r, _, _ := user32.NewProc("MessageBoxW").Call(0, uintptr(unsafe.Pointer(m)), uintptr(unsafe.Pointer(t)), flags)
	return int(r)
}

func exists(p string) bool { _, err := os.Stat(p); return err == nil }

// install télécharge la dernière version et l'extrait dans dest.
func install(dest string) error {
	if err := os.MkdirAll(dest, 0o755); err != nil {
		return err
	}
	client := &http.Client{Timeout: 3 * time.Minute}
	resp, err := client.Get(releaseZip)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("GitHub a répondu %s", resp.Status)
	}
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		return err
	}
	z, err := zip.NewReader(bytes.NewReader(data), int64(len(data)))
	if err != nil {
		return err
	}
	n := 0
	for _, f := range z.File {
		name := filepath.Base(f.Name)
		if f.FileInfo().IsDir() || !appFiles[name] {
			continue
		}
		rc, err := f.Open()
		if err != nil {
			return err
		}
		b, err := io.ReadAll(rc)
		rc.Close()
		if err != nil {
			return err
		}
		if err := os.WriteFile(filepath.Join(dest, name), b, 0o644); err != nil {
			return err
		}
		n++
	}
	if !exists(filepath.Join(dest, "gamelauncher.py")) {
		return fmt.Errorf("archive incomplète (%d fichiers)", n)
	}
	return nil
}

func main() {
	exe, _ := os.Executable()
	dir := filepath.Dir(exe)
	if !exists(filepath.Join(dir, "gamelauncher.py")) {
		dest := filepath.Join(os.Getenv("LOCALAPPDATA"), "Programs", "gameLauncher")
		if !exists(filepath.Join(dest, "gamelauncher.py")) {
			if messageBox("gameLauncher", "gameLauncher n'est pas encore installé sur ce PC.\n\nLe télécharger et l'installer maintenant ? (environ 1 Mo)\n\nDossier : "+dest, 0x24) != 6 {
				return
			}
			if err := install(dest); err != nil {
				messageBox("gameLauncher", "L'installation a échoué :\n"+err.Error()+"\n\nVérifie ta connexion internet et réessaie.", 0x10)
				return
			}
		}
		dir = dest
		if e := filepath.Join(dest, "gameLauncher.exe"); exists(e) {
			exe = e
		}
	}
	appDir, appExe = dir, exe
	if len(os.Args) > 2 && os.Args[1] == "--window" {
		runWindow(os.Args[2])
		return
	}
	if startServer(os.Args[1:]) {
		return // gameLauncher tourne maintenant tout seul
	}
	if messageBox("gameLauncher", "Python est introuvable sur ce PC.\n\nInstalle Python 3 depuis python.org en cochant « Add python.exe to PATH », puis relance gameLauncher.\n\nOuvrir la page de téléchargement ?", 0x34) == 6 {
		exec.Command("rundll32", "url.dll,FileProtocolHandler", "https://www.python.org/downloads/").Start()
	}
}

var appDir, appExe string

// startServer lance gamelauncher.py avec Python, sans fenêtre noire.
func startServer(extra []string) bool {
	dir, exe := appDir, appExe
	script := filepath.Join(dir, "gamelauncher.py")
	// pythonw = Python sans console ; on se rabat sur python si besoin
	tries := [][]string{{"pyw", "-3"}, {"pythonw"}, {"py", "-3"}, {"python"}}
	for _, t := range tries {
		path, err := exec.LookPath(t[0])
		if err != nil || strings.Contains(strings.ToLower(path), `\windowsapps\`) {
			continue // ignore le faux « python » du Microsoft Store
		}
		args := append(append(append([]string{}, t[1:]...), script), extra...)
		cmd := exec.Command(path, args...)
		cmd.Dir = dir
		cmd.Env = append(os.Environ(), "GAMELAUNCHER_EXE="+exe)
		cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: createNoWindow}
		if err := cmd.Start(); err == nil {
			return true
		}
	}
	return false
}
