import { memo } from "react";

interface CardProps {
  onSave: () => void;
}

function Card({ onSave }: CardProps) {
  return <button onClick={onSave}>Save</button>;
}

export default memo(Card);
