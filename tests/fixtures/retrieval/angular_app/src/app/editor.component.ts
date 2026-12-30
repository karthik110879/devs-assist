import { Component, inject } from "@angular/core";
import { ArticleService, Cache } from "./article.service";

@Component({
  selector: "app-editor",
  templateUrl: "./editor.component.html",
  styleUrls: ["./editor.component.css"],
})
export class EditorComponent {
  private cache = inject(Cache);

  constructor(private readonly articles: ArticleService) {}

  submit(article) {
    this.articles.save(article);
    this.cache.get();
  }
}
