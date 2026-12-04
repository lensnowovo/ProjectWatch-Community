import { useRef, useState, type DragEvent, type ReactNode } from "react";

const FILE_TYPES = [".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".txt"];

export default function ProjectEntryForm({ name, files, onName, onFiles, onCreate, busy, busyLabel = "正在建立…", locked, unavailable, notice, secondary, action = "开始监控" }: {
  name: string;
  files: File[];
  onName: (value: string) => void;
  onFiles: (files: File[]) => void;
  onCreate: () => void;
  busy: boolean;
  busyLabel?: string;
  locked?: boolean;
  unavailable?: boolean;
  notice?: ReactNode;
  secondary?: ReactNode;
  action?: string;
}) {
  const picker = useRef<HTMLInputElement>(null);
  const dragDepth = useRef(0);
  const [dragging, setDragging] = useState(false);
  const [fileError, setFileError] = useState("");
  const disabled = busy || locked;

  const addFiles = (incoming: FileList) => {
    if (disabled) return;
    const next = [...files];
    let message = "";
    for (const file of incoming) {
      const extension = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
      if (!FILE_TYPES.includes(extension)) {
        message = "支持 PDF、Word、PPT、Excel 和 TXT 文件。";
        continue;
      }
      if (next.some(existing => existing.name === file.name && existing.size === file.size && existing.lastModified === file.lastModified)) continue;
      if (next.length === 10) {
        message = "每个项目最多可附 10 份文件。";
        break;
      }
      next.push(file);
    }
    setFileError(message);
    onFiles(next);
  };
  const isFileDrag = (event: DragEvent) => event.dataTransfer.types.includes("Files");

  return <form className={`project-entry-quick${dragging ? " is-dragging" : ""}`}
    aria-label="添加监控项目" onSubmit={event => {
      event.preventDefault();
      if (!busy && !unavailable && name.trim()) onCreate();
    }}
    onDragEnter={event => {
      if (!isFileDrag(event)) return;
      event.preventDefault();
      dragDepth.current++;
      if (!disabled) setDragging(true);
    }}
    onDragOver={event => {
      if (!isFileDrag(event)) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = disabled ? "none" : "copy";
    }}
    onDragLeave={event => {
      if (!isFileDrag(event)) return;
      dragDepth.current = Math.max(0, dragDepth.current - 1);
      if (!dragDepth.current) setDragging(false);
    }}
    onDrop={event => {
      if (!event.dataTransfer.files.length) return;
      event.preventDefault();
      dragDepth.current = 0;
      setDragging(false);
      addFiles(event.dataTransfer.files);
    }}>
    <div className="project-entry-composer">
      <input className="project-entry-name" autoFocus value={name} aria-label="公司名称" maxLength={200}
        disabled={disabled} placeholder="输入公司名称" onChange={event => onName(event.target.value)} />
      <button className="btn btn-primary project-entry-go" type="submit" aria-describedby={notice ? "project-entry-notice" : undefined}
        disabled={busy || unavailable || !name.trim()}>
        {busy ? busyLabel : action}<span aria-hidden="true">→</span>
      </button>
    </div>
    <input ref={picker} type="file" aria-label="选择文件" hidden multiple accept={FILE_TYPES.join(",")} disabled={disabled}
      onChange={event => {
        if (event.target.files) addFiles(event.target.files);
        event.target.value = "";
      }} />
    <div className="project-entry-composer-tools">
      <div className="project-entry-attachments">
        <button className="btn btn-ghost btn-sm" type="button" title="选择文件，或拖入输入区"
          onClick={() => picker.current?.click()} disabled={disabled}>
          <span aria-hidden="true">＋</span> 添加文件
        </button>
        {dragging && <span className="muted" role="status">松开添加文件</span>}
      </div>
      {secondary}
    </div>
    {files.length > 0 && <ul className="project-entry-file-list" aria-label="已添加文件">
      {files.map((file, index) => <li key={index}>
        <span title={file.name}>{file.name}</span>
        <button className="btn btn-ghost btn-sm" type="button" aria-label={`移除 ${file.name}`} disabled={disabled}
          onClick={() => onFiles(files.filter((_, fileIndex) => index !== fileIndex))}>×</button>
      </li>)}
    </ul>}
    {fileError && <p className="project-entry-caption" role="alert">{fileError}</p>}
    {notice && <p id="project-entry-notice" className="project-entry-caption" role="status">{notice}</p>}
  </form>;
}
