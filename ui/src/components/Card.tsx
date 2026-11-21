import type { DragEventHandler, ReactNode } from "react";
import "./Card.css";

interface CardProps {
  children: ReactNode;
  className?: string;
  /** BOARDUI-14: an epic card as a drop target for a dragged task. */
  onDragOver?: DragEventHandler<HTMLDivElement>;
  onDragLeave?: DragEventHandler<HTMLDivElement>;
  onDrop?: DragEventHandler<HTMLDivElement>;
}

/** A raised surface used for list items, summaries, and panels. */
export function Card({ children, className, onDragOver, onDragLeave, onDrop }: CardProps) {
  const classes = className ? `card ${className}` : "card";
  return (
    <div className={classes} onDragOver={onDragOver} onDragLeave={onDragLeave} onDrop={onDrop}>
      {children}
    </div>
  );
}
