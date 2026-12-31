class JobsController < ApplicationController
  before_action :set_job, only: [:show, :publish]
  before_action :authenticate_user!, except: :index
  skip_before_action :set_locale, only: %i[publish]

  def index
    @jobs = Job.where(open: true)
  end

  def show
  end

  def create
    @job = Job.new(job_params)
    if @job.save
      Notifier.call(@job)
      Stripe::Charge.sync(@job)
    else
      render :new
    end
  end

  def publish
    @job.publish!
    render partial: "form"
  end

  private

  def set_job
    @job = Job.find(params[:id])
  end

  def job_params
    params.require(:job)
  end
end
