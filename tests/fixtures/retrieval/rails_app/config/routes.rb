Rails.application.routes.draw do
  resources :jobs, except: [:destroy] do
    member do
      post :publish
    end
  end
  namespace :admin do
    resource :profile, only: :show
  end
  get "about", to: "pages#about"
  root to: "jobs#index"
end
