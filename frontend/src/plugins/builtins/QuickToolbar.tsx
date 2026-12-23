import { Camera, Check, Cpu, Slash } from 'lucide-react';

interface QuickToolbarProps {
  attachScreenshot: boolean;
  onToggleScreenshot: () => void;
  onInsertCommand: (text: string) => void;
  onSnapshotSystemCard: () => void;
}

export function QuickToolbar({
  attachScreenshot,
  onToggleScreenshot,
  onInsertCommand,
  onSnapshotSystemCard,
}: QuickToolbarProps) {
  return (
    <div className="agy-quick" role="group" aria-label="快捷工具">
      <button
        type="button"
        onClick={() => onInsertCommand('/plan ')}
        aria-label="插入 /plan 规划指令"
      >
        <Slash size={12} />
        <span>plan<span className="hidden sm:inline"> 规划</span></span>
      </button>
      <button
        type="button"
        onClick={() => onInsertCommand('/compact')}
        aria-label="插入 /compact 压缩指令"
      >
        <Slash size={12} />
        <span>compact<span className="hidden sm:inline"> 压缩</span></span>
      </button>
      <button
        type="button"
        onClick={onToggleScreenshot}
        aria-pressed={attachScreenshot}
        aria-label="附带电脑截屏"
      >
        {attachScreenshot ? <Check size={15} /> : <Camera size={15} />}
        <span><span className="hidden sm:inline">{attachScreenshot ? '已附带' : '附带电脑'}</span>截屏</span>
      </button>
      <button
        type="button"
        onClick={onSnapshotSystemCard}
        aria-label="电脑速览"
      >
        <Cpu size={15} />
        <span><span className="hidden sm:inline">电脑</span>速览</span>
      </button>
    </div>
  );
}
