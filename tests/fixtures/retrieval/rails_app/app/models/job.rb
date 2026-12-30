class Job < ApplicationRecord
  include Trackable
  belongs_to :author, class_name: "User"
  belongs_to :owner, polymorphic: true
  has_many :categories
  before_save :normalize_title, unless: :locked?

  def publish!
    track
  end

  def self.sync
  end

  private

  def normalize_title
    self.title = title.strip
  end
end
