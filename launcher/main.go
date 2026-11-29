// gameLauncher.exe : petit lanceur Windows qui démarre gamelauncher.py avec Python.
package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
)

func main() {
	exe, _ := os.Executable()
	dir := filepath.Dir(exe)
	script := filepath.Join(dir, "gamelauncher.py")
	if _, err := os.Stat(script); err != nil {
		fmt.Println("gamelauncher.py est introuvable : garde gameLauncher.exe dans le même dossier que gamelauncher.py et index.html.")
		pause()
		return
	}
	tries := [][]string{{"py", "-3", script}, {"python", script}, {"python3", script}}
	for _, t := range tries {
		path, err := exec.LookPath(t[0])
		if err != nil {
			continue
		}
		cmd := exec.Command(path, t[1:]...)
		cmd.Dir = dir
		cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
		if err := cmd.Run(); err != nil {
			fmt.Println("\ngameLauncher s'est arrêté :", err)
			pause()
		}
		return
	}
	fmt.Println("Python est introuvable. Installe-le depuis https://www.python.org/downloads/")
	fmt.Println("(coche « Add python.exe to PATH » pendant l'installation), puis relance gameLauncher.exe.")
	pause()
}

func pause() {
	fmt.Print("\nAppuie sur Entrée pour fermer…")
	fmt.Scanln()
}
