; 自定义 NSIS 安装脚本（electron-builder nsis.include）
;
; 背景：Electron 43 在 Windows 上启动时会检查 NUL 设备是否可用，若系统禁用了
; Null 驱动（部分精简/加固版 Windows），会在 Node 初始化阶段直接 FATAL 退出：
;   Unable to open nul device needed for initialization, aborting startup.
; 此时 main.js 尚未执行，窗口和日志都不会出现。
;
; Electron 40+ 支持 --no-stdio-init 跳过 stdio 初始化来规避该问题。参数必须在
; 进程启动命令行上，无法在应用代码里追加，所以在这里让安装程序创建的所有
; 快捷方式以及“安装完成后运行”都默认带上该参数。

!define APP_LAUNCH_ARGS "--no-stdio-init"

!macro customInstall
  ; 快捷方式创建后（含升级时保留的旧快捷方式）重写一次，确保带上启动参数。
  !ifndef DO_NOT_CREATE_START_MENU_SHORTCUT
    ${if} ${FileExists} "$newStartMenuLink"
      CreateShortCut "$newStartMenuLink" "$appExe" "${APP_LAUNCH_ARGS}" "$appExe" 0 "" "" "${APP_DESCRIPTION}"
      ClearErrors
      WinShell::SetLnkAUMI "$newStartMenuLink" "${APP_ID}"
    ${endIf}
  !endif

  !ifndef DO_NOT_CREATE_DESKTOP_SHORTCUT
    ${if} ${FileExists} "$newDesktopLink"
      CreateShortCut "$newDesktopLink" "$appExe" "${APP_LAUNCH_ARGS}" "$appExe" 0 "" "" "${APP_DESCRIPTION}"
      ClearErrors
      WinShell::SetLnkAUMI "$newDesktopLink" "${APP_ID}"
    ${endIf}
  !endif
!macroend

; 覆盖默认“安装完成页”的运行逻辑：直接启动 exe 并带上启动参数。
!macro customFinishPage
  !ifndef HIDE_RUN_AFTER_FINISH
    Function StartApp
      ${if} ${isUpdated}
        StrCpy $1 "${APP_LAUNCH_ARGS} --updated"
      ${else}
        StrCpy $1 "${APP_LAUNCH_ARGS}"
      ${endif}
      ${StdUtils.ExecShellAsUser} $0 "$appExe" "open" "$1"
    FunctionEnd

    !define MUI_FINISHPAGE_RUN
    !define MUI_FINISHPAGE_RUN_FUNCTION "StartApp"
  !endif
  !insertmacro MUI_PAGE_FINISH
!macroend
