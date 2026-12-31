import { HttpClient } from "@angular/common/http";

export class ArticleService {
  constructor(private http: HttpClient) {}

  save(article: Article) {
    return this.http.get("/articles");
  }
}

export class Cache {
  get() {}
  save() {}
}

export interface Article {
  title: string;
}

export type ArticleId = string;

export enum Status {
  Draft,
}
