import { Button } from "library";
import { SaveCard, Row } from "@/components";
import { track } from "../track";

export function Page({ items, onClose }) {
  const handleSave = () => track("save");
  const renderRow = (item) => <Row item={item} />;
  return (
    <div>
      <SaveCard onSave={handleSave} />
      <Button onClick={onClose} onHover={track} />
      {items.map(renderRow)}
    </div>
  );
}
