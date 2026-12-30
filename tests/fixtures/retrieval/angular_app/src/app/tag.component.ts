import { Component } from "@angular/core";

@Component({
  selector: "app-tag",
  template: `
    <span (click)="remove()">x</span>
  `,
})
export class TagComponent {
  remove() {}
}
